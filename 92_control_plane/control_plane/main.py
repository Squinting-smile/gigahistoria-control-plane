"""Public control-plane API and static operator console."""

from __future__ import annotations

from collections import defaultdict
from contextlib import asynccontextmanager
import hmac
from pathlib import Path
import time
from typing import Any, Callable

from fastapi import Cookie, Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .commands import ROLE_ORDER, command_catalog, require_command, role_allows
from .config import Settings
from .security import agent_signature, valid_agent_timestamp
from .store import Store


COOKIE_NAME = "gh_cp_session"
STATIC_ROOT = Path(__file__).resolve().parents[1] / "static"


class LoginRequest(BaseModel):
    email: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=1, max_length=500)


class UserCreateRequest(BaseModel):
    email: str = Field(min_length=3, max_length=320)
    display_name: str = Field(min_length=1, max_length=100)
    role: str
    password: str = Field(min_length=12, max_length=500)


class JobCreateRequest(BaseModel):
    operation: str = Field(min_length=1, max_length=80)
    payload: dict[str, Any] = Field(default_factory=dict)


class LeaseRequest(BaseModel):
    local_approved: bool = False


class ResultRequest(BaseModel):
    succeeded: bool
    result: dict[str, Any] = Field(default_factory=dict)
    error: str = Field(default="", max_length=4000)


class RejectRequest(BaseModel):
    reason: str = Field(min_length=1, max_length=1000)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    store = Store(settings.database_url)
    login_failures: dict[str, list[float]] = defaultdict(list)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        store.initialize(settings.bootstrap_admin_email, settings.bootstrap_admin_password)
        yield

    app = FastAPI(title="Gigahistoria Public Control Plane", version="0.1.0", lifespan=lifespan)
    app.state.settings = settings
    app.state.store = store

    @app.middleware("http")
    async def security_boundary(request: Request, call_next: Callable):
        length = int(request.headers.get("content-length", "0") or 0)
        if length > 1024 * 1024:
            return Response("Request body too large", status_code=413)
        if request.method in {"POST", "PUT", "PATCH", "DELETE"} and request.url.path.startswith("/api/"):
            origin = request.headers.get("origin")
            if origin and origin.rstrip("/") != settings.public_origin:
                return Response("Origin is not allowed", status_code=403)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
            "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        )
        return response

    def current_session(session_token: str = Cookie(default="", alias=COOKIE_NAME)) -> tuple[dict[str, Any], str]:
        session = store.session_user(session_token)
        if not session:
            raise HTTPException(status_code=401, detail="Authentication required")
        return session

    def current_user(session: tuple[dict[str, Any], str] = Depends(current_session)) -> dict[str, Any]:
        return session[0]

    def csrf_guard(
        csrf: str = Header(default="", alias="X-CSRF-Token"),
        session: tuple[dict[str, Any], str] = Depends(current_session),
    ) -> dict[str, Any]:
        if not csrf or not hmac.compare_digest(csrf, session[1]):
            raise HTTPException(status_code=403, detail="CSRF validation failed")
        return session[0]

    def admin_user(user: dict[str, Any] = Depends(csrf_guard)) -> dict[str, Any]:
        if user["role"] != "admin":
            raise HTTPException(status_code=403, detail="Administrator role required")
        return user

    async def agent_guard(
        request: Request,
        agent_id: str = Header(default="", alias="X-Agent-Id"),
        timestamp: str = Header(default="", alias="X-Agent-Timestamp"),
        nonce: str = Header(default="", alias="X-Agent-Nonce"),
        signature: str = Header(default="", alias="X-Agent-Signature"),
    ) -> str:
        if not settings.agent_id or not settings.agent_secret:
            raise HTTPException(status_code=503, detail="Agent authentication is not configured")
        if agent_id != settings.agent_id or not valid_agent_timestamp(timestamp) or len(nonce) < 16:
            raise HTTPException(status_code=401, detail="Invalid agent authentication")
        expected = agent_signature(
            settings.agent_secret, request.method, request.url.path, timestamp, nonce, await request.body()
        )
        if not hmac.compare_digest(signature, expected):
            raise HTTPException(status_code=401, detail="Invalid agent signature")
        if not store.register_nonce(nonce, agent_id):
            raise HTTPException(status_code=409, detail="Agent request replay detected")
        return agent_id

    @app.get("/healthz")
    def health() -> dict[str, Any]:
        return {"status": "ok", "version": app.version}

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon() -> Response:
        return Response(status_code=204)

    @app.get("/api/auth/status")
    def auth_status(session_token: str = Cookie(default="", alias=COOKIE_NAME)) -> dict[str, Any]:
        session = store.session_user(session_token)
        if not session:
            return {"authenticated": False}
        return {"authenticated": True, "user": {**session[0], "csrf_token": session[1]}}

    @app.post("/api/auth/login")
    def login(request: LoginRequest, response: Response, http_request: Request) -> dict[str, Any]:
        address = http_request.client.host if http_request.client else "unknown"
        now = time.monotonic()
        failures = [value for value in login_failures[address] if now - value < 300]
        login_failures[address] = failures
        if len(failures) >= 5:
            raise HTTPException(status_code=429, detail="Too many failed login attempts")
        user = store.authenticate(request.email.strip().lower(), request.password)
        if not user:
            failures.append(now)
            raise HTTPException(status_code=401, detail="Invalid email or password")
        login_failures.pop(address, None)
        token, csrf = store.create_login_session(user["user_id"], settings.session_hours)
        response.set_cookie(
            COOKIE_NAME,
            token,
            max_age=settings.session_hours * 3600,
            httponly=True,
            secure=settings.secure_cookies,
            samesite="strict",
            path="/",
        )
        store.audit(user["user_id"], "auth.login", "", {"address": address})
        return {"user": {**user, "csrf_token": csrf}}

    @app.post("/api/auth/logout")
    def logout(
        response: Response,
        session_token: str = Cookie(default="", alias=COOKIE_NAME),
        user: dict[str, Any] = Depends(csrf_guard),
    ) -> dict[str, str]:
        store.delete_login_session(session_token)
        store.audit(user["user_id"], "auth.logout", "", {})
        response.delete_cookie(COOKIE_NAME, path="/")
        return {"status": "logged_out"}

    @app.get("/api/auth/me")
    def me(session: tuple[dict[str, Any], str] = Depends(current_session)) -> dict[str, Any]:
        return {**session[0], "csrf_token": session[1]}

    @app.get("/api/catalog")
    def catalog(user: dict[str, Any] = Depends(current_user)) -> list[dict[str, Any]]:
        return [row for row in command_catalog() if role_allows(user["role"], row["minimum_role"])]

    @app.get("/api/users")
    def users(user: dict[str, Any] = Depends(current_user)) -> list[dict[str, Any]]:
        if user["role"] != "admin":
            raise HTTPException(status_code=403, detail="Administrator role required")
        return store.list_users()

    @app.post("/api/users")
    def user_create(request: UserCreateRequest, admin: dict[str, Any] = Depends(admin_user)) -> dict[str, Any]:
        if request.role not in ROLE_ORDER:
            raise HTTPException(status_code=400, detail="Unknown role")
        try:
            user = store.create_user(
                request.email.strip().lower(), request.display_name.strip(), request.role, request.password
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        store.audit(admin["user_id"], "user.create", user["user_id"], {"role": request.role})
        return user

    @app.post("/api/users/{user_id}/disable")
    def user_disable(user_id: str, admin: dict[str, Any] = Depends(admin_user)) -> dict[str, Any]:
        if user_id == admin["user_id"]:
            raise HTTPException(status_code=400, detail="Use another administrator to disable this account")
        try:
            user = store.disable_user(user_id)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        store.audit(admin["user_id"], "user.disable", user_id, {})
        return user

    @app.get("/api/jobs")
    def jobs(user: dict[str, Any] = Depends(current_user)) -> list[dict[str, Any]]:
        if user["role"] == "contributor":
            raise HTTPException(status_code=403, detail="Contributor has no operational job access")
        return store.list_jobs(created_by=user["user_id"] if user["role"] == "viewer" else "")

    @app.post("/api/jobs")
    def job_create(request: JobCreateRequest, user: dict[str, Any] = Depends(csrf_guard)) -> dict[str, Any]:
        try:
            spec = require_command(request.operation)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not role_allows(user["role"], spec.minimum_role):
            raise HTTPException(status_code=403, detail="Role cannot create this operation")
        if len(str(request.payload)) > 100_000:
            raise HTTPException(status_code=413, detail="Job payload is too large")
        return store.create_job(request.operation, request.payload, user["user_id"], spec)

    @app.post("/api/jobs/{job_id}/approve")
    def job_approve(job_id: str, admin: dict[str, Any] = Depends(admin_user)) -> dict[str, Any]:
        job = store.get_job(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")
        spec = require_command(job["operation"])
        try:
            return store.approve_job(job_id, admin["user_id"], spec)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/jobs/{job_id}/cancel")
    def job_cancel(job_id: str, user: dict[str, Any] = Depends(csrf_guard)) -> dict[str, Any]:
        job = store.get_job(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")
        if user["role"] != "admin" and job["created_by"] != user["user_id"]:
            raise HTTPException(status_code=403, detail="Only the creator or an admin can cancel this job")
        try:
            return store.cancel_job(job_id, user["user_id"])
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/api/agent/jobs/pending")
    def agent_pending(agent: str = Depends(agent_guard)) -> list[dict[str, Any]]:
        return store.pending_jobs(agent)

    @app.post("/api/agent/jobs/{job_id}/lease")
    def agent_lease(
        job_id: str, request: LeaseRequest, agent: str = Depends(agent_guard)
    ) -> dict[str, Any]:
        try:
            return store.lease_job(job_id, agent, request.local_approved)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/agent/jobs/{job_id}/result")
    def agent_result(
        job_id: str, request: ResultRequest, agent: str = Depends(agent_guard)
    ) -> dict[str, Any]:
        try:
            return store.finish_job(job_id, agent, request.succeeded, request.result, request.error)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/agent/jobs/{job_id}/reject")
    def agent_reject(
        job_id: str, request: RejectRequest, agent: str = Depends(agent_guard)
    ) -> dict[str, Any]:
        try:
            job = store.cancel_job(job_id, agent)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        store.audit(agent, "job.local_reject", job_id, {"reason": request.reason})
        return job

    app.mount("/static", StaticFiles(directory=STATIC_ROOT), name="static")

    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(STATIC_ROOT / "index.html")

    return app


app = create_app()
