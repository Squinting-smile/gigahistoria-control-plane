"""SQLite persistence for UI previews, jobs, and audit events."""

from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterator

from settings import CONTROL_ROOT


DB_PATH = CONTROL_ROOT / "control.db"


def now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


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
        with self.connect() as connection:
            connection.executescript(
                """
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS previews (
                    preview_token TEXT PRIMARY KEY,
                    operation TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    result_json TEXT NOT NULL,
                    input_hash TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    consumed_at TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS jobs (
                    job_id TEXT PRIMARY KEY,
                    operation TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    state TEXT NOT NULL,
                    result_json TEXT NOT NULL DEFAULT '{}',
                    error TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    started_at TEXT NOT NULL DEFAULT '',
                    completed_at TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS job_events (
                    event_seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id TEXT NOT NULL,
                    level TEXT NOT NULL,
                    message TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_job_events_job
                    ON job_events(job_id, event_seq);
                CREATE TABLE IF NOT EXISTS ui_audit (
                    audit_id TEXT PRIMARY KEY,
                    operation TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    outcome TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS contributors (
                    contributor_id TEXT PRIMARY KEY,
                    display_name TEXT NOT NULL,
                    token_hash TEXT NOT NULL UNIQUE,
                    status TEXT NOT NULL DEFAULT 'active',
                    created_at TEXT NOT NULL,
                    last_used_at TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS submissions (
                    submission_id TEXT PRIMARY KEY,
                    contributor_id TEXT NOT NULL,
                    original_name TEXT NOT NULL,
                    stored_path TEXT NOT NULL,
                    file_hash TEXT NOT NULL,
                    file_size INTEGER NOT NULL,
                    media_type TEXT NOT NULL,
                    metadata_json TEXT NOT NULL,
                    checks_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    submitted_at TEXT NOT NULL,
                    reviewed_at TEXT NOT NULL DEFAULT '',
                    reviewed_by TEXT NOT NULL DEFAULT '',
                    decision_note TEXT NOT NULL DEFAULT '',
                    accepted_paths_json TEXT NOT NULL DEFAULT '{}'
                );
                CREATE INDEX IF NOT EXISTS idx_submissions_contributor
                    ON submissions(contributor_id, submitted_at);
                CREATE INDEX IF NOT EXISTS idx_submissions_hash
                    ON submissions(file_hash, status);
                """
            )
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

    def create_job(self, operation: str, payload: dict[str, Any]) -> str:
        created_at = now_text()
        job_id = "JOB_" + uuid.uuid4().hex[:24].upper()
        with self.connect() as connection:
            connection.execute(
                """INSERT INTO jobs
                (job_id, operation, payload_json, state, created_at)
                VALUES (?, ?, ?, 'queued', ?)""",
                (
                    job_id,
                    operation,
                    json.dumps(payload, ensure_ascii=False, sort_keys=True),
                    created_at,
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

    def audit(self, operation: str, payload: dict[str, Any], outcome: str) -> None:
        created_at = now_text()
        audit_id = "AUD_" + uuid.uuid4().hex[:24].upper()
        with self.connect() as connection:
            connection.execute(
                """INSERT INTO ui_audit
                (audit_id, operation, payload_json, outcome, created_at)
                VALUES (?, ?, ?, ?, ?)""",
                (
                    audit_id,
                    operation,
                    json.dumps(payload, ensure_ascii=False, sort_keys=True),
                    outcome,
                    created_at,
                ),
            )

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
                WHERE file_hash = ? AND status NOT IN ('rejected', 'withdrawn')
                ORDER BY submitted_at DESC LIMIT 1""",
                (file_hash,),
            ).fetchone()
        return dict(row) if row else None

    def create_submission(self, row: dict[str, Any]) -> dict[str, Any]:
        with self.connect() as connection:
            connection.execute(
                """INSERT INTO submissions
                (submission_id, contributor_id, original_name, stored_path, file_hash,
                 file_size, media_type, metadata_json, checks_json, status, submitted_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    row["submission_id"], row["contributor_id"], row["original_name"],
                    row["stored_path"], row["file_hash"], row["file_size"],
                    row["media_type"], json.dumps(row["metadata"], ensure_ascii=False, sort_keys=True),
                    json.dumps(row["checks"], ensure_ascii=False, sort_keys=True),
                    row["status"], row["submitted_at"],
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

    def update_submission(
        self,
        submission_id: str,
        status: str,
        reviewed_by: str = "",
        decision_note: str = "",
        accepted_paths: dict[str, str] | None = None,
    ) -> dict[str, Any] | None:
        reviewed_at = now_text() if reviewed_by else ""
        with self.connect() as connection:
            connection.execute(
                """UPDATE submissions SET status = ?, reviewed_at = ?, reviewed_by = ?,
                decision_note = ?, accepted_paths_json = ? WHERE submission_id = ?""",
                (
                    status, reviewed_at, reviewed_by, decision_note,
                    json.dumps(accepted_paths or {}, ensure_ascii=False, sort_keys=True),
                    submission_id,
                ),
            )
        return self.get_submission(submission_id)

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
        result["checks"] = json.loads(result.pop("checks_json"))
        result["accepted_paths"] = json.loads(result.pop("accepted_paths_json"))
        return result
