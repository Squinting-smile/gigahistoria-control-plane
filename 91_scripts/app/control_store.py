"""SQLite persistence for UI previews, jobs, and audit events."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterator

from settings import CONTROL_ROOT


DB_PATH = CONTROL_ROOT / "control.db"
CONTROL_SCHEMA_VERSION = 3
OPERATOR_ROLES = {"admin", "operator", "review_manager", "viewer"}
AUDIT_ACTOR: ContextVar[dict[str, str]] = ContextVar(
    "gigahistoria_audit_actor",
    default={"actor_id": "local_admin", "actor_name": "local_admin", "actor_role": "admin"},
)

BASE_SCHEMA_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS previews (
        preview_token TEXT PRIMARY KEY, operation TEXT NOT NULL,
        payload_json TEXT NOT NULL, result_json TEXT NOT NULL,
        input_hash TEXT NOT NULL, created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL, consumed_at TEXT NOT NULL DEFAULT ''
    )""",
    """CREATE TABLE IF NOT EXISTS jobs (
        job_id TEXT PRIMARY KEY, operation TEXT NOT NULL,
        payload_json TEXT NOT NULL, state TEXT NOT NULL,
        result_json TEXT NOT NULL DEFAULT '{}', error TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL, started_at TEXT NOT NULL DEFAULT '',
        completed_at TEXT NOT NULL DEFAULT '', actor_id TEXT NOT NULL DEFAULT '',
        actor_name TEXT NOT NULL DEFAULT '', actor_role TEXT NOT NULL DEFAULT ''
    )""",
    """CREATE TABLE IF NOT EXISTS job_events (
        event_seq INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL,
        level TEXT NOT NULL, message TEXT NOT NULL, created_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_job_events_job ON job_events(job_id, event_seq)",
    """CREATE TABLE IF NOT EXISTS ui_audit (
        audit_id TEXT PRIMARY KEY, operation TEXT NOT NULL,
        payload_json TEXT NOT NULL, outcome TEXT NOT NULL, created_at TEXT NOT NULL,
        actor_id TEXT NOT NULL DEFAULT '', actor_name TEXT NOT NULL DEFAULT '',
        actor_role TEXT NOT NULL DEFAULT ''
    )""",
    """CREATE TABLE IF NOT EXISTS contributors (
        contributor_id TEXT PRIMARY KEY, display_name TEXT NOT NULL,
        token_hash TEXT NOT NULL UNIQUE, status TEXT NOT NULL DEFAULT 'active',
        created_at TEXT NOT NULL, last_used_at TEXT NOT NULL DEFAULT ''
    )""",
    """CREATE TABLE IF NOT EXISTS operators (
        operator_id TEXT PRIMARY KEY, display_name TEXT NOT NULL,
        role TEXT NOT NULL, token_hash TEXT NOT NULL UNIQUE,
        status TEXT NOT NULL DEFAULT 'active', created_at TEXT NOT NULL,
        last_used_at TEXT NOT NULL DEFAULT ''
    )""",
    """CREATE TABLE IF NOT EXISTS submissions (
        submission_id TEXT PRIMARY KEY, contributor_id TEXT NOT NULL,
        original_name TEXT NOT NULL, stored_path TEXT NOT NULL,
        file_hash TEXT NOT NULL, file_size INTEGER NOT NULL,
        media_type TEXT NOT NULL, metadata_json TEXT NOT NULL,
        checks_json TEXT NOT NULL, status TEXT NOT NULL,
        submitted_at TEXT NOT NULL, reviewed_at TEXT NOT NULL DEFAULT '',
        reviewed_by TEXT NOT NULL DEFAULT '', decision_note TEXT NOT NULL DEFAULT '',
        accepted_paths_json TEXT NOT NULL DEFAULT '{}',
        upload_session_id TEXT NOT NULL DEFAULT '', asset_id TEXT NOT NULL DEFAULT '',
        source_work_id TEXT NOT NULL DEFAULT '', source_version_id TEXT NOT NULL DEFAULT '',
        inferred_metadata_json TEXT NOT NULL DEFAULT '{}',
        metadata_confirmed_at TEXT NOT NULL DEFAULT '',
        metadata_confirmed_by TEXT NOT NULL DEFAULT '', duplicate_of TEXT NOT NULL DEFAULT '',
        supersedes_submission_id TEXT NOT NULL DEFAULT '',
        parser_name TEXT NOT NULL DEFAULT '', parser_version TEXT NOT NULL DEFAULT ''
    )""",
    "CREATE INDEX IF NOT EXISTS idx_submissions_contributor ON submissions(contributor_id, submitted_at)",
    "CREATE INDEX IF NOT EXISTS idx_submissions_hash ON submissions(file_hash, status)",
    """CREATE TABLE IF NOT EXISTS submission_events (
        event_seq INTEGER PRIMARY KEY AUTOINCREMENT, submission_id TEXT NOT NULL,
        event_type TEXT NOT NULL, from_status TEXT NOT NULL DEFAULT '',
        to_status TEXT NOT NULL DEFAULT '', actor TEXT NOT NULL DEFAULT '',
        note TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_submission_events_submission ON submission_events(submission_id, event_seq)",
)

SUBMISSION_COLUMN_ADDITIONS = {
    "upload_session_id": "TEXT NOT NULL DEFAULT ''",
    "asset_id": "TEXT NOT NULL DEFAULT ''",
    "source_work_id": "TEXT NOT NULL DEFAULT ''",
    "source_version_id": "TEXT NOT NULL DEFAULT ''",
    "inferred_metadata_json": "TEXT NOT NULL DEFAULT '{}'",
    "metadata_confirmed_at": "TEXT NOT NULL DEFAULT ''",
    "metadata_confirmed_by": "TEXT NOT NULL DEFAULT ''",
    "duplicate_of": "TEXT NOT NULL DEFAULT ''",
    "supersedes_submission_id": "TEXT NOT NULL DEFAULT ''",
    "parser_name": "TEXT NOT NULL DEFAULT ''",
    "parser_version": "TEXT NOT NULL DEFAULT ''",
}

REQUIRED_CONTROL_COLUMNS = {
    "previews": {"preview_token", "operation", "payload_json", "result_json", "input_hash", "expires_at"},
    "jobs": {
        "job_id", "operation", "payload_json", "state", "result_json", "error",
        "actor_id", "actor_name", "actor_role",
    },
    "job_events": {"event_seq", "job_id", "level", "message", "created_at"},
    "ui_audit": {
        "audit_id", "operation", "payload_json", "outcome", "created_at",
        "actor_id", "actor_name", "actor_role",
    },
    "contributors": {"contributor_id", "display_name", "token_hash", "status"},
    "operators": {"operator_id", "display_name", "role", "token_hash", "status"},
    "submissions": {
        "submission_id", "contributor_id", "original_name", "stored_path",
        "file_hash", "metadata_json", "checks_json", "status",
        *SUBMISSION_COLUMN_ADDITIONS,
    },
    "submission_events": {"event_seq", "submission_id", "event_type", "actor", "created_at"},
    "schema_migrations": {"version", "name", "applied_at"},
}


def now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def set_audit_actor(actor: dict[str, str]) -> None:
    AUDIT_ACTOR.set(
        {
            "actor_id": str(actor.get("actor_id") or "local_admin"),
            "actor_name": str(actor.get("actor_name") or "local_admin"),
            "actor_role": str(actor.get("actor_role") or "admin"),
        }
    )


def current_audit_actor() -> dict[str, str]:
    return dict(AUDIT_ACTOR.get())


class ControlStore:
    def __init__(self, path: Path = DB_PATH) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path, timeout=30)
        connection.row_factory = sqlite3.Row
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _initialize(self) -> None:
        self._migrate()
        with self.connect() as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            self._validate_schema(connection)
            interrupted = connection.execute(
                "SELECT job_id FROM jobs WHERE state IN ('queued', 'running')"
            ).fetchall()
            for row in interrupted:
                connection.execute(
                    """UPDATE jobs SET state = 'failed', error = ?, completed_at = ?
                    WHERE job_id = ?""",
                    ("本地服务已重启；请重新预演并执行", now_text(), row["job_id"]),
                )
                connection.execute(
                    """INSERT INTO job_events (job_id, level, message, created_at)
                    VALUES (?, 'error', ?, ?)""",
                    (row["job_id"], "服务重启，未完成作业已安全终止", now_text()),
                )

        self.prune()

    def _schema_version(self) -> int:
        if not self.path.is_file() or self.path.stat().st_size == 0:
            return 0
        connection = sqlite3.connect(f"file:{self.path.as_posix()}?mode=ro", uri=True)
        try:
            exists = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
            ).fetchone()
            if not exists:
                return 0
            row = connection.execute(
                "SELECT COALESCE(MAX(version), 0) FROM schema_migrations"
            ).fetchone()
            return int(row[0] if row else 0)
        finally:
            connection.close()

    def _backup_for_migration(self, old_version: int) -> Path | None:
        if not self.path.is_file() or self.path.stat().st_size == 0:
            return None
        backup_root = self.path.parent / "backups" / "control_db"
        backup_root.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        backup = backup_root / (
            f"control-before-v{old_version}-to-v{CONTROL_SCHEMA_VERSION}-{stamp}.db"
        )
        source = sqlite3.connect(self.path)
        destination = sqlite3.connect(backup)
        try:
            source.backup(destination)
            if destination.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise sqlite3.DatabaseError("迁移前控制库备份完整性检查失败")
        finally:
            destination.close()
            source.close()
        return backup

    def _restore_migration_backup(self, backup: Path | None) -> None:
        for suffix in ("-wal", "-shm"):
            Path(str(self.path) + suffix).unlink(missing_ok=True)
        if backup:
            temp = self.path.with_suffix(".restore.tmp")
            shutil.copy2(backup, temp)
            os.replace(temp, self.path)
        else:
            self.path.unlink(missing_ok=True)

    @staticmethod
    def _apply_v1(connection: sqlite3.Connection) -> None:
        for statement in BASE_SCHEMA_STATEMENTS:
            connection.execute(statement)

    @staticmethod
    def _apply_v2(connection: sqlite3.Connection) -> None:
        columns = {
            row[1] for row in connection.execute("PRAGMA table_info(submissions)").fetchall()
        }
        for name, definition in SUBMISSION_COLUMN_ADDITIONS.items():
            if name not in columns:
                connection.execute(f"ALTER TABLE submissions ADD COLUMN {name} {definition}")

    @staticmethod
    def _apply_v3(connection: sqlite3.Connection) -> None:
        additions = {
            "jobs": {
                "actor_id": "TEXT NOT NULL DEFAULT ''",
                "actor_name": "TEXT NOT NULL DEFAULT ''",
                "actor_role": "TEXT NOT NULL DEFAULT ''",
            },
            "ui_audit": {
                "actor_id": "TEXT NOT NULL DEFAULT ''",
                "actor_name": "TEXT NOT NULL DEFAULT ''",
                "actor_role": "TEXT NOT NULL DEFAULT ''",
            },
        }
        for table, fields in additions.items():
            columns = {
                row[1]
                for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
            }
            for name, definition in fields.items():
                if name not in columns:
                    connection.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
        connection.execute(BASE_SCHEMA_STATEMENTS[6])

    @staticmethod
    def _validate_schema(connection: sqlite3.Connection) -> None:
        failures = []
        for table, required in REQUIRED_CONTROL_COLUMNS.items():
            columns = {
                row[1]
                for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
            }
            missing = sorted(required - columns)
            if missing:
                failures.append(f"{table}: {', '.join(missing)}")
        if failures:
            raise sqlite3.DatabaseError("控制库字段合同不完整：" + "；".join(failures))

    def _migrate(self) -> None:
        old_version = self._schema_version()
        if old_version > CONTROL_SCHEMA_VERSION:
            raise RuntimeError(
                f"控制库版本 {old_version} 高于程序支持版本 {CONTROL_SCHEMA_VERSION}，已拒绝写入"
            )
        if old_version == CONTROL_SCHEMA_VERSION:
            return
        backup = self._backup_for_migration(old_version)
        connection = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY, name TEXT NOT NULL,
                    applied_at TEXT NOT NULL
                )"""
            )
            migrations = (
                (1, "initial_control_schema", self._apply_v1),
                (2, "submission_ingestion_metadata", self._apply_v2),
                (3, "operator_roles_and_audit_actor", self._apply_v3),
            )
            for version, name, migration in migrations:
                if version <= old_version:
                    continue
                migration(connection)
                connection.execute(
                    "INSERT INTO schema_migrations(version, name, applied_at) VALUES (?, ?, ?)",
                    (version, name, now_text()),
                )
            self._validate_schema(connection)
            connection.execute(f"PRAGMA user_version={CONTROL_SCHEMA_VERSION}")
            if connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise sqlite3.DatabaseError("迁移后控制库完整性检查失败")
            connection.execute("COMMIT")
        except Exception:
            try:
                connection.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            connection.close()
            self._restore_migration_backup(backup)
            raise
        else:
            connection.close()

    def prune(self, retention_days: int = 90) -> dict[str, int]:
        cutoff = (datetime.now() - timedelta(days=retention_days)).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        preview_cutoff = (datetime.now() - timedelta(days=7)).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        with self.connect() as connection:
            previews = connection.execute(
                """DELETE FROM previews
                WHERE expires_at < ? AND (consumed_at != '' OR created_at < ?)""",
                (now_text(), preview_cutoff),
            ).rowcount
            events = connection.execute(
                """DELETE FROM job_events WHERE job_id IN (
                    SELECT job_id FROM jobs
                    WHERE state IN ('completed', 'failed') AND completed_at < ?
                )""",
                (cutoff,),
            ).rowcount
            jobs = connection.execute(
                """DELETE FROM jobs
                WHERE state IN ('completed', 'failed') AND completed_at < ?""",
                (cutoff,),
            ).rowcount
            audits = connection.execute(
                "DELETE FROM ui_audit WHERE created_at < ?",
                (cutoff,),
            ).rowcount
        return {
            "previews": previews,
            "job_events": events,
            "jobs": jobs,
            "ui_audit": audits,
        }

    def create_preview(
        self,
        operation: str,
        payload: dict[str, Any],
        result: dict[str, Any],
        input_hash: str,
        ttl_minutes: int = 30,
    ) -> dict[str, Any]:
        created_at = now_text()
        expires_at = (datetime.now() + timedelta(minutes=ttl_minutes)).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        token = "PVT_" + uuid.uuid4().hex[:24].upper()
        with self.connect() as connection:
            connection.execute(
                """INSERT INTO previews
                (preview_token, operation, payload_json, result_json, input_hash,
                 created_at, expires_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    token,
                    operation,
                    json.dumps(payload, ensure_ascii=False, sort_keys=True),
                    json.dumps(result, ensure_ascii=False, sort_keys=True),
                    input_hash,
                    created_at,
                    expires_at,
                ),
            )
        return {
            "preview_token": token,
            "operation": operation,
            "result": result,
            "input_hash": input_hash,
            "expires_at": expires_at,
        }

    def require_preview(
        self,
        token: str,
        operation: str,
        payload: dict[str, Any],
        input_hash: str,
    ) -> dict[str, Any]:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT * FROM previews WHERE preview_token = ?", (token,)
            ).fetchone()
        if not row:
            raise ValueError("预演记录不存在，请重新预演")
        if row["operation"] != operation:
            raise ValueError("预演操作类型不匹配")
        expected_payload = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        if row["payload_json"] != expected_payload:
            raise ValueError("执行参数与预演参数不一致")
        if row["input_hash"] != input_hash:
            raise RuntimeError("PREVIEW_STALE：输入内容已变化，请重新预演")
        if datetime.strptime(row["expires_at"], "%Y-%m-%d %H:%M:%S") < datetime.now():
            raise ValueError("预演已过期，请重新预演")
        if row["consumed_at"]:
            raise ValueError("预演已被使用，请重新预演")
        return json.loads(row["result_json"])

    def consume_preview(self, token: str) -> None:
        with self.connect() as connection:
            cursor = connection.execute(
                """UPDATE previews SET consumed_at = ?
                WHERE preview_token = ? AND consumed_at = ''""",
                (now_text(), token),
            )
            if cursor.rowcount != 1:
                raise ValueError("预演已被使用，请重新预演")

    def create_job(
        self,
        operation: str,
        payload: dict[str, Any],
        actor: dict[str, str] | None = None,
    ) -> str:
        created_at = now_text()
        job_id = "JOB_" + uuid.uuid4().hex[:24].upper()
        actor = actor or current_audit_actor()
        with self.connect() as connection:
            connection.execute(
                """INSERT INTO jobs
                (job_id, operation, payload_json, state, created_at,
                 actor_id, actor_name, actor_role)
                VALUES (?, ?, ?, 'queued', ?, ?, ?, ?)""",
                (
                    job_id,
                    operation,
                    json.dumps(payload, ensure_ascii=False, sort_keys=True),
                    created_at,
                    actor["actor_id"],
                    actor["actor_name"],
                    actor["actor_role"],
                ),
            )
        self.add_event(job_id, "info", "任务已进入队列")
        return job_id

    def update_job(
        self,
        job_id: str,
        state: str,
        result: dict[str, Any] | None = None,
        error: str = "",
    ) -> None:
        fields = ["state = ?", "error = ?"]
        values: list[Any] = [state, error]
        if result is not None:
            fields.append("result_json = ?")
            values.append(json.dumps(result, ensure_ascii=False, sort_keys=True))
        if state == "running":
            fields.append("started_at = ?")
            values.append(now_text())
        if state in {"completed", "failed"}:
            fields.append("completed_at = ?")
            values.append(now_text())
        values.append(job_id)
        with self.connect() as connection:
            connection.execute(
                f"UPDATE jobs SET {', '.join(fields)} WHERE job_id = ?",
                values,
            )

    def add_event(self, job_id: str, level: str, message: str) -> None:
        with self.connect() as connection:
            connection.execute(
                """INSERT INTO job_events (job_id, level, message, created_at)
                VALUES (?, ?, ?, ?)""",
                (job_id, level, message, now_text()),
            )

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT * FROM jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
        return self._job_row(row) if row else None

    def list_jobs(self, limit: int = 30) -> list[dict[str, Any]]:
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [self._job_row(row) for row in rows]

    def events_after(self, job_id: str, after: int = 0) -> list[dict[str, Any]]:
        with self.connect() as connection:
            rows = connection.execute(
                """SELECT * FROM job_events
                WHERE job_id = ? AND event_seq > ? ORDER BY event_seq""",
                (job_id, after),
            ).fetchall()
        return [dict(row) for row in rows]

    def audit(
        self,
        operation: str,
        payload: dict[str, Any],
        outcome: str,
        actor: dict[str, str] | None = None,
    ) -> None:
        created_at = now_text()
        audit_id = "AUD_" + uuid.uuid4().hex[:24].upper()
        actor = actor or current_audit_actor()
        with self.connect() as connection:
            connection.execute(
                """INSERT INTO ui_audit
                (audit_id, operation, payload_json, outcome, created_at,
                 actor_id, actor_name, actor_role)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    audit_id,
                    operation,
                    json.dumps(payload, ensure_ascii=False, sort_keys=True),
                    outcome,
                    created_at,
                    actor["actor_id"],
                    actor["actor_name"],
                    actor["actor_role"],
                ),
            )

    def create_operator(
        self, display_name: str, role: str, token_hash: str
    ) -> dict[str, Any]:
        if role not in OPERATOR_ROLES - {"admin"}:
            raise ValueError("可创建角色必须是 operator、review_manager 或 viewer")
        operator_id = "OPR_" + uuid.uuid4().hex[:16].upper()
        created_at = now_text()
        with self.connect() as connection:
            connection.execute(
                """INSERT INTO operators
                (operator_id, display_name, role, token_hash, created_at)
                VALUES (?, ?, ?, ?, ?)""",
                (operator_id, display_name, role, token_hash, created_at),
            )
        return {
            "operator_id": operator_id,
            "display_name": display_name,
            "role": role,
            "status": "active",
            "created_at": created_at,
            "last_used_at": "",
        }

    def authenticate_operator(self, token_hash: str) -> dict[str, Any] | None:
        with self.connect() as connection:
            row = connection.execute(
                """SELECT operator_id, display_name, role, status, created_at, last_used_at
                FROM operators WHERE token_hash = ?""",
                (token_hash,),
            ).fetchone()
            if not row or row["status"] != "active":
                return None
            current_used_at = str(row["last_used_at"] or "")
            cutoff = (datetime.now() - timedelta(minutes=5)).strftime(
                "%Y-%m-%d %H:%M:%S"
            )
            used_at = current_used_at
            if not current_used_at or current_used_at < cutoff:
                used_at = now_text()
                connection.execute(
                    "UPDATE operators SET last_used_at = ? WHERE operator_id = ?",
                    (used_at, row["operator_id"]),
                )
        result = dict(row)
        result["last_used_at"] = used_at
        return result

    def list_operators(self) -> list[dict[str, Any]]:
        with self.connect() as connection:
            rows = connection.execute(
                """SELECT operator_id, display_name, role, status, created_at, last_used_at
                FROM operators ORDER BY created_at DESC"""
            ).fetchall()
        return [dict(row) for row in rows]

    def set_operator_status(self, operator_id: str, status: str) -> bool:
        if status not in {"active", "disabled"}:
            raise ValueError("未知操作员状态")
        with self.connect() as connection:
            cursor = connection.execute(
                "UPDATE operators SET status = ? WHERE operator_id = ?",
                (status, operator_id),
            )
        return cursor.rowcount == 1

    def create_contributor(self, display_name: str, token_hash: str) -> dict[str, Any]:
        contributor_id = "CTR_" + uuid.uuid4().hex[:16].upper()
        created_at = now_text()
        with self.connect() as connection:
            connection.execute(
                """INSERT INTO contributors
                (contributor_id, display_name, token_hash, created_at)
                VALUES (?, ?, ?, ?)""",
                (contributor_id, display_name, token_hash, created_at),
            )
        return {
            "contributor_id": contributor_id,
            "display_name": display_name,
            "status": "active",
            "created_at": created_at,
            "last_used_at": "",
        }

    def authenticate_contributor(self, token_hash: str) -> dict[str, Any] | None:
        with self.connect() as connection:
            row = connection.execute(
                """SELECT contributor_id, display_name, status, created_at, last_used_at
                FROM contributors WHERE token_hash = ?""",
                (token_hash,),
            ).fetchone()
            if not row or row["status"] != "active":
                return None
            used_at = now_text()
            connection.execute(
                "UPDATE contributors SET last_used_at = ? WHERE contributor_id = ?",
                (used_at, row["contributor_id"]),
            )
        result = dict(row)
        result["last_used_at"] = used_at
        return result

    def list_contributors(self) -> list[dict[str, Any]]:
        with self.connect() as connection:
            rows = connection.execute(
                """SELECT contributor_id, display_name, status, created_at, last_used_at
                FROM contributors ORDER BY created_at DESC"""
            ).fetchall()
        return [dict(row) for row in rows]

    def set_contributor_status(self, contributor_id: str, status: str) -> bool:
        with self.connect() as connection:
            cursor = connection.execute(
                "UPDATE contributors SET status = ? WHERE contributor_id = ?",
                (status, contributor_id),
            )
        return cursor.rowcount == 1

    def duplicate_submission(self, file_hash: str) -> dict[str, Any] | None:
        with self.connect() as connection:
            row = connection.execute(
                """SELECT submission_id, status FROM submissions
                WHERE file_hash = ? AND status NOT IN ('rejected', 'withdrawn', 'removed')
                ORDER BY submitted_at DESC LIMIT 1""",
                (file_hash,),
            ).fetchone()
        return dict(row) if row else None

    def create_submission(self, row: dict[str, Any]) -> dict[str, Any]:
        with self.connect() as connection:
            connection.execute(
                """INSERT INTO submissions
                (submission_id, contributor_id, original_name, stored_path, file_hash,
                 file_size, media_type, metadata_json, checks_json, status, submitted_at,
                 upload_session_id, asset_id, source_work_id, source_version_id,
                 inferred_metadata_json, parser_name, parser_version)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    row["submission_id"], row["contributor_id"], row["original_name"],
                    row["stored_path"], row["file_hash"], row["file_size"],
                    row["media_type"], json.dumps(row["metadata"], ensure_ascii=False, sort_keys=True),
                    json.dumps(row["checks"], ensure_ascii=False, sort_keys=True),
                    row["status"], row["submitted_at"], row.get("upload_session_id", ""),
                    row.get("asset_id", ""), row.get("source_work_id", ""),
                    row.get("source_version_id", ""),
                    json.dumps(row.get("inferred_metadata", {}), ensure_ascii=False, sort_keys=True),
                    row.get("parser_name", ""), row.get("parser_version", ""),
                ),
            )
            connection.execute(
                """INSERT INTO submission_events
                (submission_id, event_type, to_status, actor, created_at)
                VALUES (?, 'created', ?, ?, ?)""",
                (
                    row["submission_id"],
                    row["status"],
                    row["contributor_id"],
                    row["submitted_at"],
                ),
            )
        return self.get_submission(row["submission_id"]) or {}

    def get_submission(self, submission_id: str) -> dict[str, Any] | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT * FROM submissions WHERE submission_id = ?",
                (submission_id,),
            ).fetchone()
        return self._submission_row(row) if row else None

    def list_submissions(self, contributor_id: str = "") -> list[dict[str, Any]]:
        with self.connect() as connection:
            if contributor_id:
                rows = connection.execute(
                    """SELECT * FROM submissions WHERE contributor_id = ?
                    ORDER BY submitted_at DESC""",
                    (contributor_id,),
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT * FROM submissions ORDER BY submitted_at DESC"
                ).fetchall()
        return [self._submission_row(row) for row in rows]

    def submission_usage(
        self,
        contributor_id: str,
        since: str,
    ) -> dict[str, int]:
        with self.connect() as connection:
            daily = connection.execute(
                """SELECT COUNT(*) AS file_count, COALESCE(SUM(file_size), 0) AS bytes
                FROM submissions WHERE contributor_id = ? AND submitted_at >= ?""",
                (contributor_id, since),
            ).fetchone()
            total = connection.execute(
                "SELECT COALESCE(SUM(file_size), 0) AS bytes FROM submissions"
            ).fetchone()
        return {
            "daily_files": int(daily["file_count"]),
            "daily_bytes": int(daily["bytes"]),
            "total_bytes": int(total["bytes"]),
        }

    def update_submission(
        self,
        submission_id: str,
        status: str,
        reviewed_by: str = "",
        decision_note: str = "",
        accepted_paths: dict[str, str] | None = None,
    ) -> dict[str, Any] | None:
        transitions = {
            "pending_acceptance": {"accepted", "rejected", "withdrawn", "machine_check_failed"},
            "machine_check_failed": {"pending_acceptance", "rejected", "withdrawn", "purged"},
            "accepted": {"imported", "removed", "superseded"},
            "superseded": {"accepted", "removed"},
            "removed": {"purged"},
            "rejected": {"purged"},
            "withdrawn": {"purged"},
            "imported": set(),
            "purged": set(),
        }
        with self.connect() as connection:
            current = connection.execute(
                """SELECT status, reviewed_at, reviewed_by, decision_note,
                accepted_paths_json FROM submissions WHERE submission_id = ?""",
                (submission_id,),
            ).fetchone()
            if not current:
                return None
            from_status = str(current["status"])
            if status != from_status and status not in transitions.get(from_status, set()):
                raise ValueError(f"非法提交状态流转: {from_status} -> {status}")
            next_reviewed_at = now_text() if reviewed_by else str(current["reviewed_at"])
            next_reviewer = reviewed_by or str(current["reviewed_by"])
            next_note = decision_note or str(current["decision_note"])
            next_paths = (
                json.dumps(accepted_paths, ensure_ascii=False, sort_keys=True)
                if accepted_paths is not None
                else str(current["accepted_paths_json"])
            )
            cursor = connection.execute(
                """UPDATE submissions SET status = ?, reviewed_at = ?, reviewed_by = ?,
                decision_note = ?, accepted_paths_json = ? WHERE submission_id = ?""",
                (
                    status, next_reviewed_at, next_reviewer, next_note,
                    next_paths,
                    submission_id,
                ),
            )
            if cursor.rowcount == 1 and status != from_status:
                connection.execute(
                    """INSERT INTO submission_events
                    (submission_id, event_type, from_status, to_status, actor, note, created_at)
                    VALUES (?, 'status_changed', ?, ?, ?, ?, ?)""",
                    (
                        submission_id,
                        from_status,
                        status,
                        reviewed_by,
                        decision_note,
                        now_text(),
                    ),
                )
        return self.get_submission(submission_id)

    def list_submission_events(self, submission_id: str) -> list[dict[str, Any]]:
        with self.connect() as connection:
            rows = connection.execute(
                """SELECT * FROM submission_events WHERE submission_id = ?
                ORDER BY event_seq""",
                (submission_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def update_submission_metadata(
        self,
        submission_id: str,
        metadata: dict[str, Any],
        confirmed_by: str = "",
    ) -> dict[str, Any] | None:
        with self.connect() as connection:
            cursor = connection.execute(
                """UPDATE submissions SET metadata_json = ?, metadata_confirmed_at = ?,
                metadata_confirmed_by = ? WHERE submission_id = ?""",
                (
                    json.dumps(metadata, ensure_ascii=False, sort_keys=True),
                    now_text() if confirmed_by else "",
                    confirmed_by,
                    submission_id,
                ),
            )
        return self.get_submission(submission_id) if cursor.rowcount == 1 else None

    def update_submission_inference(
        self,
        submission_id: str,
        inferred_metadata: dict[str, Any],
    ) -> dict[str, Any] | None:
        with self.connect() as connection:
            cursor = connection.execute(
                """UPDATE submissions SET metadata_json = ?, inferred_metadata_json = ?
                WHERE submission_id = ?""",
                (
                    json.dumps(inferred_metadata, ensure_ascii=False, sort_keys=True),
                    json.dumps(inferred_metadata, ensure_ascii=False, sort_keys=True),
                    submission_id,
                ),
            )
        return self.get_submission(submission_id) if cursor.rowcount == 1 else None

    def update_submission_identity(
        self,
        submission_id: str,
        *,
        asset_id: str,
        source_work_id: str,
        source_version_id: str,
        supersedes_submission_id: str = "",
    ) -> dict[str, Any] | None:
        with self.connect() as connection:
            cursor = connection.execute(
                """UPDATE submissions SET asset_id = ?, source_work_id = ?,
                source_version_id = ?, supersedes_submission_id = ?
                WHERE submission_id = ?""",
                (
                    asset_id,
                    source_work_id,
                    source_version_id,
                    supersedes_submission_id,
                    submission_id,
                ),
            )
        return self.get_submission(submission_id) if cursor.rowcount == 1 else None

    def purge_submission(self, submission_id: str, reviewed_by: str) -> dict[str, Any] | None:
        """Replace a submission with a content-free audit tombstone."""
        with self.connect() as connection:
            current = connection.execute(
                "SELECT status FROM submissions WHERE submission_id = ?",
                (submission_id,),
            ).fetchone()
            if not current:
                return None
            from_status = str(current["status"])
            if from_status not in {"removed", "rejected", "withdrawn", "machine_check_failed"}:
                raise ValueError(f"当前状态不能彻底删除: {from_status}")
            cursor = connection.execute(
                """UPDATE submissions SET original_name = '[purged]', stored_path = '',
                file_hash = '', file_size = 0, media_type = '', metadata_json = '{}',
                checks_json = '{}', status = 'purged', reviewed_at = ?, reviewed_by = ?,
                decision_note = '上传文件已彻底删除', accepted_paths_json = '{}',
                asset_id = '', source_work_id = '', source_version_id = '',
                inferred_metadata_json = '{}', duplicate_of = '',
                supersedes_submission_id = '', parser_name = '', parser_version = ''
                WHERE submission_id = ?""",
                (now_text(), reviewed_by, submission_id),
            )
            if cursor.rowcount == 1:
                connection.execute(
                    """INSERT INTO submission_events
                    (submission_id, event_type, from_status, to_status, actor, note, created_at)
                    VALUES (?, 'purged', ?, 'purged', ?, '上传文件已彻底删除', ?)""",
                    (submission_id, from_status, reviewed_by, now_text()),
                )
        return self.get_submission(submission_id) if cursor.rowcount == 1 else None

    @staticmethod
    def _job_row(row: sqlite3.Row) -> dict[str, Any]:
        result = dict(row)
        result["payload"] = json.loads(result.pop("payload_json"))
        result["result"] = json.loads(result.pop("result_json"))
        return result

    @staticmethod
    def _submission_row(row: sqlite3.Row) -> dict[str, Any]:
        result = dict(row)
        result["metadata"] = json.loads(result.pop("metadata_json"))
        result["inferred_metadata"] = json.loads(
            result.pop("inferred_metadata_json", "{}") or "{}"
        )
        result["checks"] = json.loads(result.pop("checks_json"))
        result["accepted_paths"] = json.loads(result.pop("accepted_paths_json"))
        return result
