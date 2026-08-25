"""Outbound-only agent for executing approved control-plane jobs locally."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from app.services import (
    dashboard,
    execute_evidence_action,
    execute_generation,
    execute_maintenance,
    execute_review_action,
    execute_review_plan,
    maintenance_preview,
    preview_evidence_action,
    preview_generation,
    preview_review_plan,
    review_action_preview,
    validate_local,
)
from settings import CONTROL_ROOT
from vault_io import atomic_write_json, workflow_lock


INBOX_PATH = CONTROL_ROOT / "remote_agent_inbox.json"
ALLOWED_REVIEW_ACTIONS = {
    "dispatch",
    "refresh",
    "apply",
    "finalize",
    "cancel",
    "archive",
}
ALLOWED_EVIDENCE_ACTIONS = {
    "corpus-prepare",
    "index",
    "candidates",
    "assessment",
    "package",
    "hash-migrate",
}
ALLOWED_MAINTENANCE_ACTIONS = {"publish", "rollback", "compact"}


class AgentError(RuntimeError):
    pass


@dataclass(frozen=True)
class AgentConfig:
    control_plane_url: str
    agent_id: str
    agent_secret: str
    allow_http: bool = False

    @classmethod
    def from_env(cls) -> "AgentConfig":
        config = cls(
            control_plane_url=os.environ.get(
                "GIGAHISTORIA_CONTROL_PLANE_URL", ""
            ).rstrip("/"),
            agent_id=os.environ.get("GIGAHISTORIA_AGENT_ID", "").strip(),
            agent_secret=os.environ.get("GIGAHISTORIA_AGENT_SECRET", ""),
            allow_http=os.environ.get("GIGAHISTORIA_AGENT_ALLOW_HTTP", "").lower()
            in {"1", "true", "yes"},
        )
        config.validate()
        return config

    def validate(self) -> None:
        parsed = urlparse(self.control_plane_url)
        if parsed.scheme not in ({"https", "http"} if self.allow_http else {"https"}):
            raise AgentError(
                "Control plane must use HTTPS; HTTP is only allowed for explicit local testing"
            )
        if (
            not parsed.netloc
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise AgentError("Invalid control-plane URL")
        if not self.agent_id or len(self.agent_secret) < 32:
            raise AgentError(
                "Agent ID and a secret of at least 32 characters are required"
            )


def canonical_json(value: Any) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def signed_headers(
    config: AgentConfig, method: str, path: str, body: bytes
) -> dict[str, str]:
    timestamp = str(int(time.time()))
    nonce = secrets.token_urlsafe(24)
    body_hash = hashlib.sha256(body).hexdigest()
    canonical = "\n".join((timestamp, nonce, method.upper(), path, body_hash)).encode(
        "utf-8"
    )
    signature = hmac.new(
        config.agent_secret.encode("utf-8"), canonical, hashlib.sha256
    ).hexdigest()
    return {
        "Content-Type": "application/json",
        "X-Agent-Id": config.agent_id,
        "X-Agent-Timestamp": timestamp,
        "X-Agent-Nonce": nonce,
        "X-Agent-Signature": signature,
    }


class ControlPlaneClient:
    def __init__(self, config: AgentConfig, timeout: int = 30) -> None:
        self.config = config
        self.timeout = timeout

    def request(
        self, method: str, path: str, payload: dict[str, Any] | None = None
    ) -> Any:
        body = canonical_json(payload) if payload is not None else b""
        request = Request(
            self.config.control_plane_url + path,
            data=body if method != "GET" else None,
            headers=signed_headers(self.config, method, path, body),
            method=method,
        )
        try:
            with urlopen(request, timeout=self.timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise AgentError(
                f"Control plane returned HTTP {exc.code}: {detail}"
            ) from exc
        except URLError as exc:
            raise AgentError(f"Cannot reach control plane: {exc.reason}") from exc

    def pending(self) -> list[dict[str, Any]]:
        return self.request("GET", "/api/agent/jobs/pending")

    def lease(self, job_id: str, local_approved: bool) -> dict[str, Any]:
        return self.request(
            "POST",
            f"/api/agent/jobs/{job_id}/lease",
            {"local_approved": local_approved},
        )

    def result(
        self, job_id: str, succeeded: bool, result: dict[str, Any], error: str = ""
    ) -> dict[str, Any]:
        return self.request(
            "POST",
            f"/api/agent/jobs/{job_id}/result",
            {"succeeded": succeeded, "result": result, "error": error},
        )

    def reject(self, job_id: str, reason: str) -> dict[str, Any]:
        return self.request(
            "POST", f"/api/agent/jobs/{job_id}/reject", {"reason": reason}
        )


def _inbox() -> dict[str, Any]:
    if not INBOX_PATH.exists():
        return {"jobs": {}}
    try:
        value = json.loads(INBOX_PATH.read_text(encoding="utf-8"))
        return value if isinstance(value.get("jobs"), dict) else {"jobs": {}}
    except (OSError, json.JSONDecodeError):
        return {"jobs": {}}


def _save_inbox(value: dict[str, Any]) -> None:
    INBOX_PATH.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(INBOX_PATH, value)


def sync_pending(client: ControlPlaneClient) -> list[dict[str, Any]]:
    remote = client.pending()
    local = _inbox()
    previous = local["jobs"]
    jobs = {}
    for job in remote:
        saved = previous.get(job["job_id"], {})
        local_fields = {
            key: saved[key]
            for key in (
                "local_decision",
                "local_decided_at",
                "execution_state",
                "execution_started_at",
                "execution_finished_at",
                "execution_succeeded",
                "execution_result",
                "execution_error",
            )
            if key in saved
        }
        jobs[job["job_id"]] = {**job, "local_decision": "pending", **local_fields}
    local = {"updated_at": time.strftime("%Y-%m-%d %H:%M:%S"), "jobs": jobs}
    _save_inbox(local)
    return list(jobs.values())


def set_local_decision(job_id: str, decision: str) -> dict[str, Any]:
    inbox = _inbox()
    job = inbox["jobs"].get(job_id)
    if not job:
        raise AgentError("Job is not present in the local inbox; run pending first")
    if decision == "approved" and not job.get("requires_local_approval"):
        raise AgentError("This read-only job does not need local approval")
    job["local_decision"] = decision
    job["local_decided_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    _save_inbox(inbox)
    return job


def _update_local_job(job_id: str, **values: Any) -> dict[str, Any]:
    inbox = _inbox()
    job = inbox["jobs"].get(job_id)
    if not job:
        raise AgentError("Job is missing from the local execution ledger")
    job.update(values)
    _save_inbox(inbox)
    return job


def resolve_uncertain(
    job_id: str, succeeded: bool, result: dict[str, Any], error: str
) -> dict[str, Any]:
    inbox = _inbox()
    job = inbox["jobs"].get(job_id)
    if not job or job.get("execution_state") != "running":
        raise AgentError("Job is not in the uncertain running state")
    job.update(
        execution_state="result_pending",
        execution_finished_at=time.strftime("%Y-%m-%d %H:%M:%S"),
        execution_succeeded=succeeded,
        execution_result=result,
        execution_error=error,
    )
    _save_inbox(inbox)
    return job


def _check_keys(
    payload: dict[str, Any], allowed: set[str], required: set[str] = frozenset()
) -> None:
    if not isinstance(payload, dict):
        raise AgentError("Job payload must be an object")
    unknown = set(payload) - allowed
    missing = required - set(payload)
    if unknown or missing:
        raise AgentError(
            f"Invalid payload keys; unknown={sorted(unknown)}, missing={sorted(missing)}"
        )


def _text(payload: dict[str, Any], name: str, maximum: int = 200) -> str:
    value = payload.get(name, "")
    if not isinstance(value, str) or len(value) > maximum or "\x00" in value:
        raise AgentError(f"Invalid text field: {name}")
    return value


def _identifier(payload: dict[str, Any], name: str) -> str:
    value = _text(payload, name, 120)
    if not value or not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise AgentError(f"Invalid identifier field: {name}")
    return value


def _boolean(payload: dict[str, Any], name: str, default: bool = False) -> bool:
    value = payload.get(name, default)
    if not isinstance(value, bool):
        raise AgentError(f"Invalid boolean field: {name}")
    return value


def _optional_int(
    payload: dict[str, Any], name: str, minimum: int = 1, maximum: int = 100_000
) -> int | None:
    value = payload.get(name)
    if value is None:
        return None
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not minimum <= value <= maximum
    ):
        raise AgentError(f"Invalid integer field: {name}")
    return value


def execute_allowlisted(operation: str, payload: dict[str, Any]) -> dict[str, Any]:
    if operation == "dashboard.snapshot":
        _check_keys(payload, {"source", "chapter"})
        return dashboard(_text(payload, "source"), _text(payload, "chapter"))
    if operation == "validate.local":
        _check_keys(payload, set())
        return validate_local()
    if operation in {"generation.preview", "generation.execute"}:
        _check_keys(payload, {"kind", "source", "chapter", "limit"}, {"kind"})
        kind = _text(payload, "kind", 30)
        if kind not in {
            "bootstrap",
            "traceability",
            "semantic",
            "corpus-split",
            "element-bind",
            "relation",
            "relation-reset",
        }:
            raise AgentError("Invalid generation kind")
        args = (
            kind,
            _text(payload, "source"),
            _text(payload, "chapter"),
            _optional_int(payload, "limit"),
        )
        return (
            preview_generation(*args)
            if operation.endswith("preview")
            else execute_generation(*args)
        )
    if operation in {"review.plan.preview", "review.plan.execute"}:
        allowed = {
            "stage",
            "source",
            "chapter",
            "batch_size",
            "statuses",
            "limit",
            "dependencies",
        }
        _check_keys(payload, allowed, {"stage"})
        normalized = dict(payload)
        for field in ("stage", "source", "chapter"):
            if field in normalized:
                normalized[field] = _text(payload, field)
        _optional_int(payload, "batch_size", 1, 500)
        _optional_int(payload, "limit")
        if "statuses" in payload and (
            not isinstance(payload["statuses"], list)
            or any(
                not isinstance(value, str) or len(value) > 50
                for value in payload["statuses"]
            )
        ):
            raise AgentError("Invalid statuses")
        if "dependencies" in payload and (
            not isinstance(payload["dependencies"], list)
            or any(
                not isinstance(value, str) or len(value) > 120
                for value in payload["dependencies"]
            )
        ):
            raise AgentError("Invalid dependencies")
        return (
            preview_review_plan(normalized)
            if operation.endswith("preview")
            else execute_review_plan(normalized)
        )
    if operation in {"review.action.preview", "review.action.execute"}:
        _check_keys(
            payload,
            {"plan_id", "action", "batches", "reviewer_id"},
            {"plan_id", "action"},
        )
        action = _text(payload, "action", 30)
        if action not in ALLOWED_REVIEW_ACTIONS:
            raise AgentError("Invalid review action")
        args = (
            _identifier(payload, "plan_id"),
            action,
            _text(payload, "batches", 100),
            _text(payload, "reviewer_id", 100),
        )
        if args[2] and not re.fullmatch(r"[0-9, -]+", args[2]):
            raise AgentError("Invalid batch selector")
        if args[3] and not re.fullmatch(r"ou_[A-Za-z0-9_-]+", args[3]):
            raise AgentError("Invalid reviewer ID")
        return (
            review_action_preview(*args)
            if operation.endswith("preview")
            else execute_review_action(*args)
        )
    if operation in {"evidence.preview", "evidence.execute"}:
        _check_keys(payload, {"action", "parameters"}, {"action", "parameters"})
        action = _text(payload, "action", 40)
        if action not in ALLOWED_EVIDENCE_ACTIONS or not isinstance(
            payload["parameters"], dict
        ):
            raise AgentError("Invalid Evidence operation")
        parameters = payload["parameters"]
        evidence_keys = {
            "corpus-prepare": ({"scope_id"}, {"scope_id"}),
            "index": ({"scope_id", "incremental", "allow_partial"}, {"scope_id"}),
            "candidates": ({"snapshot_id", "threshold", "top_k"}, {"snapshot_id"}),
            "assessment": ({"snapshot_id"}, {"snapshot_id"}),
            "package": ({"snapshot_id"}, {"snapshot_id"}),
            "hash-migrate": ({"snapshot_id"}, {"snapshot_id"}),
        }
        _check_keys(parameters, *evidence_keys[action])
        id_name = "scope_id" if "scope_id" in parameters else "snapshot_id"
        _identifier(parameters, id_name)
        if action == "index":
            _boolean(parameters, "incremental")
            _boolean(parameters, "allow_partial")
        if action == "candidates":
            threshold = parameters.get("threshold", 0.18)
            if (
                isinstance(threshold, bool)
                or not isinstance(threshold, (int, float))
                or not 0 <= threshold <= 1
            ):
                raise AgentError("Invalid Evidence threshold")
            _optional_int(parameters, "top_k", 1, 100)
        function: Callable = (
            preview_evidence_action
            if operation.endswith("preview")
            else execute_evidence_action
        )
        return function(action, parameters)
    if operation in {"maintenance.preview", "maintenance.execute"}:
        _check_keys(payload, {"action", "parameters"}, {"action", "parameters"})
        action = _text(payload, "action", 40)
        if action not in ALLOWED_MAINTENANCE_ACTIONS or not isinstance(
            payload["parameters"], dict
        ):
            raise AgentError("Invalid maintenance operation")
        parameters = payload["parameters"]
        maintenance_keys = {
            "publish": ({"source", "chapter"}, set()),
            "rollback": ({"event_id"}, {"event_id"}),
            "compact": (
                {
                    "keep_completed_batches",
                    "completed_retention_days",
                    "model_run_retention_days",
                },
                set(),
            ),
        }
        _check_keys(parameters, *maintenance_keys[action])
        if action == "rollback":
            _identifier(parameters, "event_id")
        elif action == "publish":
            _text(parameters, "source")
            _text(parameters, "chapter")
        else:
            _optional_int(parameters, "keep_completed_batches", 0, 100)
            _optional_int(parameters, "completed_retention_days", 1, 3650)
            _optional_int(parameters, "model_run_retention_days", 1, 3650)
        function = (
            maintenance_preview
            if operation.endswith("preview")
            else execute_maintenance
        )
        return function(action, parameters)
    raise AgentError(f"Operation is not supported by this agent: {operation}")


def run_once(client: ControlPlaneClient) -> dict[str, Any]:
    jobs = sync_pending(client)
    report_pending = next(
        (
            job
            for job in jobs
            if job.get("state") == "leased"
            and job.get("execution_state") == "result_pending"
        ),
        None,
    )
    if report_pending:
        client.result(
            report_pending["job_id"],
            bool(report_pending.get("execution_succeeded")),
            report_pending.get("execution_result") or {},
            str(report_pending.get("execution_error") or ""),
        )
        _update_local_job(report_pending["job_id"], execution_state="reported")
        return {"state": "reported", "job_id": report_pending["job_id"]}
    uncertain = next(
        (
            job
            for job in jobs
            if job.get("state") == "leased" and job.get("execution_state") == "running"
        ),
        None,
    )
    if uncertain:
        return {"state": "blocked_uncertain", "job_id": uncertain["job_id"]}
    selected = next(
        (
            job
            for job in jobs
            if job.get("state") == "approved"
            and (
                not job.get("requires_local_approval")
                or job.get("local_decision") == "approved"
            )
        ),
        None,
    )
    if not selected:
        return {"state": "idle", "pending": len(jobs)}
    local_approved = selected.get("local_decision") == "approved"
    leased = client.lease(selected["job_id"], local_approved)
    _update_local_job(
        leased["job_id"],
        execution_state="running",
        execution_started_at=time.strftime("%Y-%m-%d %H:%M:%S"),
    )
    try:
        with workflow_lock(CONTROL_ROOT / "locks" / "workflow.lock"):
            result = execute_allowlisted(leased["operation"], leased["payload"])
        succeeded = True
        error = ""
    except Exception as exc:
        result = {}
        succeeded = False
        error = str(exc)
    _update_local_job(
        leased["job_id"],
        execution_state="result_pending",
        execution_finished_at=time.strftime("%Y-%m-%d %H:%M:%S"),
        execution_succeeded=succeeded,
        execution_result=result,
        execution_error=error,
    )
    try:
        client.result(leased["job_id"], succeeded, result, error)
    except AgentError as exc:
        return {
            "state": "report_pending",
            "job_id": leased["job_id"],
            "error": str(exc),
        }
    _update_local_job(leased["job_id"], execution_state="reported")
    return {
        "state": "succeeded" if succeeded else "failed",
        "job_id": leased["job_id"],
        "result": result,
        "error": error,
    }
