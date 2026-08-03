"""SQLAlchemy persistence for users, sessions, jobs, nonces, and audit events."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
from typing import Any, Iterator
import uuid

from sqlalchemy import Boolean, DateTime, Integer, String, Text, create_engine, delete, func, select, update
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

from .commands import CommandSpec
from .security import password_hash, random_token, token_hash


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    user_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    email: Mapped[str] = mapped_column(String(320), unique=True, index=True)
    display_name: Mapped[str] = mapped_column(String(100))
    role: Mapped[str] = mapped_column(String(20), index=True)
    password_digest: Mapped[str] = mapped_column(Text)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class LoginSession(Base):
    __tablename__ = "login_sessions"
    session_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(40), index=True)
    token_digest: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    csrf_token: Mapped[str] = mapped_column(String(100))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class RemoteJob(Base):
    __tablename__ = "remote_jobs"
    job_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    operation: Mapped[str] = mapped_column(String(80), index=True)
    payload_json: Mapped[str] = mapped_column(Text)
    risk: Mapped[str] = mapped_column(String(20))
    writes_local: Mapped[bool] = mapped_column(Boolean)
    requires_local_approval: Mapped[bool] = mapped_column(Boolean)
    state: Mapped[str] = mapped_column(String(40), index=True)
    created_by: Mapped[str] = mapped_column(String(40), index=True)
    approved_by: Mapped[str] = mapped_column(String(40), default="")
    leased_by: Mapped[str] = mapped_column(String(80), default="")
    lease_attempts: Mapped[int] = mapped_column(Integer, default=0)
    result_json: Mapped[str] = mapped_column(Text, default="{}")
    error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    leased_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AgentNonce(Base):
    __tablename__ = "agent_nonces"
    nonce: Mapped[str] = mapped_column(String(100), primary_key=True)
    agent_id: Mapped[str] = mapped_column(String(80), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class AuditEvent(Base):
    __tablename__ = "audit_events"
    event_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(80), index=True)
    action: Mapped[str] = mapped_column(String(100), index=True)
    target_id: Mapped[str] = mapped_column(String(80), default="")
    detail_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


def user_dict(user: User) -> dict[str, Any]:
    return {
        "user_id": user.user_id,
        "email": user.email,
        "display_name": user.display_name,
        "role": user.role,
        "active": user.active,
        "created_at": user.created_at.isoformat(),
    }


def job_dict(job: RemoteJob) -> dict[str, Any]:
    return {
        "job_id": job.job_id,
        "operation": job.operation,
        "payload": json.loads(job.payload_json),
        "risk": job.risk,
        "writes_local": job.writes_local,
        "requires_local_approval": job.requires_local_approval,
        "state": job.state,
        "created_by": job.created_by,
        "approved_by": job.approved_by,
        "leased_by": job.leased_by,
        "lease_attempts": job.lease_attempts,
        "result": json.loads(job.result_json),
        "error": job.error,
        "created_at": job.created_at.isoformat(),
        "approved_at": job.approved_at.isoformat() if job.approved_at else "",
        "leased_at": job.leased_at.isoformat() if job.leased_at else "",
        "completed_at": job.completed_at.isoformat() if job.completed_at else "",
    }


class Store:
    def __init__(self, database_url: str) -> None:
        connect_args = {"check_same_thread": False} if database_url.startswith("sqlite") else {}
        self.engine = create_engine(database_url, pool_pre_ping=True, connect_args=connect_args)
        self.sessions = sessionmaker(self.engine, expire_on_commit=False)

    @contextmanager
    def connect(self) -> Iterator[Session]:
        session = self.sessions()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def initialize(self, admin_email: str = "", admin_password: str = "") -> None:
        Base.metadata.create_all(self.engine)
        if admin_email and admin_password:
            with self.connect() as session:
                existing = session.scalar(select(User).where(User.email == admin_email))
                if not existing:
                    session.add(
                        User(
                            user_id="USR_" + uuid.uuid4().hex[:20].upper(),
                            email=admin_email,
                            display_name="Bootstrap Admin",
                            role="admin",
                            password_digest=password_hash(admin_password),
                        )
                    )
        self.prune()

    def prune(self) -> None:
        with self.connect() as session:
            session.execute(delete(LoginSession).where(LoginSession.expires_at < utcnow()))
            session.execute(delete(AgentNonce).where(AgentNonce.created_at < utcnow() - timedelta(minutes=10)))

    def create_user(self, email: str, display_name: str, role: str, password: str) -> dict[str, Any]:
        with self.connect() as session:
            if session.scalar(select(User).where(User.email == email)):
                raise ValueError("Email already exists")
            user = User(
                user_id="USR_" + uuid.uuid4().hex[:20].upper(),
                email=email,
                display_name=display_name,
                role=role,
                password_digest=password_hash(password),
            )
            session.add(user)
        return user_dict(user)

    def list_users(self) -> list[dict[str, Any]]:
        with self.connect() as session:
            users = session.scalars(select(User).order_by(User.created_at)).all()
            return [user_dict(user) for user in users]

    def disable_user(self, user_id: str) -> dict[str, Any]:
        with self.connect() as session:
            user = session.get(User, user_id)
            if not user or not user.active:
                raise ValueError("Active user not found")
            if user.role == "admin":
                active_admins = session.scalar(
                    select(func.count()).select_from(User).where(User.role == "admin", User.active.is_(True))
                )
                if int(active_admins or 0) <= 1:
                    raise ValueError("The final active administrator cannot be disabled")
            user.active = False
            session.execute(delete(LoginSession).where(LoginSession.user_id == user_id))
        return user_dict(user)

    def authenticate(self, email: str, password: str) -> dict[str, Any] | None:
        from .security import password_matches

        with self.connect() as session:
            user = session.scalar(select(User).where(User.email == email, User.active.is_(True)))
            if not user or not password_matches(password, user.password_digest):
                return None
            return user_dict(user)

    def create_login_session(self, user_id: str, hours: int) -> tuple[str, str]:
        token = random_token()
        csrf = random_token(24)
        with self.connect() as session:
            session.add(
                LoginSession(
                    session_id="SES_" + uuid.uuid4().hex[:20].upper(),
                    user_id=user_id,
                    token_digest=token_hash(token),
                    csrf_token=csrf,
                    expires_at=utcnow() + timedelta(hours=hours),
                )
            )
        return token, csrf

    def session_user(self, token: str) -> tuple[dict[str, Any], str] | None:
        if not token:
            return None
        with self.connect() as session:
            login = session.scalar(
                select(LoginSession).where(
                    LoginSession.token_digest == token_hash(token), LoginSession.expires_at > utcnow()
                )
            )
            if not login:
                return None
            user = session.get(User, login.user_id)
            if not user or not user.active:
                return None
            return user_dict(user), login.csrf_token

    def delete_login_session(self, token: str) -> None:
        if not token:
            return
        with self.connect() as session:
            session.execute(delete(LoginSession).where(LoginSession.token_digest == token_hash(token)))

    def create_job(self, operation: str, payload: dict[str, Any], creator: str, spec: CommandSpec) -> dict[str, Any]:
        job = RemoteJob(
            job_id="JOB_" + uuid.uuid4().hex[:20].upper(),
            operation=operation,
            payload_json=json.dumps(payload, ensure_ascii=False, sort_keys=True),
            risk=spec.risk,
            writes_local=spec.writes_local,
            requires_local_approval=spec.requires_local_approval,
            state="awaiting_cloud_approval" if spec.writes_local else "approved",
            created_by=creator,
            approved_by="" if spec.writes_local else creator,
            approved_at=None if spec.writes_local else utcnow(),
        )
        with self.connect() as session:
            session.add(job)
        self.audit(creator, "job.create", job.job_id, {"operation": operation, "risk": spec.risk})
        return job_dict(job)

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self.connect() as session:
            job = session.get(RemoteJob, job_id)
            return job_dict(job) if job else None

    def list_jobs(self, limit: int = 100, created_by: str = "") -> list[dict[str, Any]]:
        with self.connect() as session:
            statement = select(RemoteJob)
            if created_by:
                statement = statement.where(RemoteJob.created_by == created_by)
            jobs = session.scalars(statement.order_by(RemoteJob.created_at.desc()).limit(limit)).all()
            return [job_dict(job) for job in jobs]

    def approve_job(self, job_id: str, approver: str, spec: CommandSpec) -> dict[str, Any]:
        with self.connect() as session:
            job = session.get(RemoteJob, job_id)
            if not job or job.state != "awaiting_cloud_approval":
                raise ValueError("Job is not awaiting cloud approval")
            if spec.requires_distinct_approver and job.created_by == approver:
                raise ValueError("This critical job requires a different administrator")
            job.state = "approved"
            job.approved_by = approver
            job.approved_at = utcnow()
        self.audit(approver, "job.approve", job_id, {})
        return job_dict(job)

    def cancel_job(self, job_id: str, actor: str) -> dict[str, Any]:
        with self.connect() as session:
            job = session.get(RemoteJob, job_id)
            if not job or job.state not in {"awaiting_cloud_approval", "approved"}:
                raise ValueError("Job can no longer be cancelled")
            job.state = "cancelled"
            job.completed_at = utcnow()
        self.audit(actor, "job.cancel", job_id, {})
        return job_dict(job)

    def pending_jobs(self, agent_id: str, limit: int = 50) -> list[dict[str, Any]]:
        with self.connect() as session:
            jobs = session.scalars(
                select(RemoteJob)
                .where(
                    (RemoteJob.state == "approved")
                    | ((RemoteJob.state == "leased") & (RemoteJob.leased_by == agent_id))
                )
                .order_by(RemoteJob.created_at)
                .limit(limit)
            ).all()
            return [job_dict(job) for job in jobs]

    def lease_job(self, job_id: str, agent_id: str, local_approved: bool) -> dict[str, Any]:
        with self.connect() as session:
            job = session.get(RemoteJob, job_id)
            if not job or job.state != "approved":
                raise ValueError("Job is not available for lease")
            if job.requires_local_approval and not local_approved:
                raise PermissionError("Local approval is required")
            result = session.execute(
                update(RemoteJob)
                .where(RemoteJob.job_id == job_id, RemoteJob.state == "approved")
                .values(
                    state="leased",
                    leased_by=agent_id,
                    leased_at=utcnow(),
                    lease_attempts=RemoteJob.lease_attempts + 1,
                )
            )
            if result.rowcount != 1:
                raise ValueError("Job was leased by another agent")
            session.flush()
            session.refresh(job)
        self.audit(agent_id, "job.lease", job_id, {"local_approved": local_approved})
        return job_dict(job)

    def finish_job(self, job_id: str, agent_id: str, succeeded: bool, result: dict[str, Any], error: str) -> dict[str, Any]:
        with self.connect() as session:
            job = session.get(RemoteJob, job_id)
            if not job or job.state != "leased" or job.leased_by != agent_id:
                raise ValueError("Agent does not own this lease")
            job.state = "succeeded" if succeeded else "failed"
            job.result_json = json.dumps(result, ensure_ascii=False, sort_keys=True)
            job.error = error[:4000]
            job.completed_at = utcnow()
        self.audit(agent_id, "job.finish", job_id, {"succeeded": succeeded})
        return job_dict(job)

    def register_nonce(self, nonce: str, agent_id: str) -> bool:
        try:
            with self.connect() as session:
                session.add(AgentNonce(nonce=nonce, agent_id=agent_id))
            return True
        except Exception:
            return False

    def audit(self, actor_id: str, action: str, target_id: str, detail: dict[str, Any]) -> None:
        with self.connect() as session:
            session.add(
                AuditEvent(
                    event_id="AUD_" + uuid.uuid4().hex[:20].upper(),
                    actor_id=actor_id,
                    action=action,
                    target_id=target_id,
                    detail_json=json.dumps(detail, ensure_ascii=False, sort_keys=True),
                )
            )
