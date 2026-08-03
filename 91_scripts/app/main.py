"""FastAPI application for the Gigahistoria local operations console."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import ipaddress
import json
from pathlib import Path
import secrets
import threading
import time
from typing import Any

from fastapi import APIRouter, Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.control_store import ControlStore
from app.job_runner import JobRunner
from app.services import (
    dashboard,
    execute_evidence_action,
    execute_evidence_scope,
    execute_generation,
    execute_maintenance,
    execute_review_action,
    execute_review_plan,
    list_chapters,
    list_evidence_scopes,
    list_history,
    list_review_plans,
    list_sources,
    maintenance_preview,
    preview_evidence_action,
    preview_evidence_scope,
    preview_generation,
    preview_review_plan,
    review_action_preview,
    validate_local,
    vault_fingerprint,
)
from review_workflow import read_plan
from settings import PIPELINE_STAGES
from app.submission_service import (
    SubmissionError,
    accept_submission,
    acceptance_preview,
    create_submission,
    new_contributor_token,
    reject_submission,
    token_hash,
    withdraw_submission,
)


UI_DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"


class GenerationRequest(BaseModel):
    source: str = ""
    chapter: str = ""
    limit: int | None = Field(default=None, ge=1)


class GenerationExecute(GenerationRequest):
    preview_token: str
    accepted: bool
    impact_count: int = Field(ge=0)


class ReviewPlanRequest(BaseModel):
    stage: str
    source: str = ""
    chapter: str = ""
    batch_size: int = Field(default=500, ge=1, le=500)
    statuses: list[str] = Field(default_factory=list)
    limit: int | None = Field(default=None, ge=1)
    dependencies: list[str] = Field(default_factory=list)


class ReviewPlanExecute(ReviewPlanRequest):
    preview_token: str
    accepted: bool
    impact_count: int = Field(ge=0)


class ReviewActionRequest(BaseModel):
    batches: str = ""
    reviewer_id: str = ""


class ReviewActionExecute(ReviewActionRequest):
    preview_token: str
    accepted: bool
    impact_count: int = Field(ge=0)


class EvidenceScopeRequest(BaseModel):
    definition: dict[str, Any]


class EvidenceScopeExecute(EvidenceScopeRequest):
    preview_token: str
    accepted: bool
    impact_count: int = Field(ge=0)


class EvidenceActionRequest(BaseModel):
    scope_id: str = ""
    snapshot_id: str = ""
    incremental: bool = False
    allow_partial: bool = False
    threshold: float = Field(default=0.18, ge=0, le=1)
    top_k: int = Field(default=5, ge=1, le=50)


class EvidenceActionExecute(EvidenceActionRequest):
    preview_token: str
    accepted: bool
    impact_count: int = Field(ge=0)


class MaintenanceRequest(BaseModel):
    source: str = ""
    chapter: str = ""
    event_id: str = ""
    keep_completed_batches: int = Field(default=1, ge=0)
    completed_retention_days: int = Field(default=30, ge=0)
    model_run_retention_days: int = Field(default=90, ge=0)


class MaintenanceExecute(MaintenanceRequest):
    preview_token: str
    accepted: bool
    impact_count: int = Field(ge=0)


class ContributorCreateRequest(BaseModel):
    display_name: str = Field(min_length=1, max_length=80)


class SubmissionDecisionRequest(BaseModel):
    reviewer: str = Field(default="admin", min_length=1, max_length=80)
    decision_note: str = Field(default="", max_length=2000)


class SubmissionDecisionExecute(SubmissionDecisionRequest):
    preview_token: str
    accepted: bool
    impact_count: int = Field(ge=0)


def _payload(model: BaseModel, *exclude: str) -> dict[str, Any]:
    return model.model_dump(exclude=set(exclude))


def _impact(result: dict[str, Any]) -> int:
    preferred = (
        "object_count",
        "candidates",
        "publishable",
        "restored_files",
        "assessments",
        "deleted",
        "changed",
        "notes",
    )
    for name in preferred:
        value = result.get(name)
        if isinstance(value, int):
            return value
    counts = result.get("counts")
    if isinstance(counts, dict):
        return sum(value for value in counts.values() if isinstance(value, int))
    return sum(value for value in result.values() if isinstance(value, int))


def create_app(
    session_token: str,
    *,
    session_expires_at: datetime | None = None,
    allowed_client_networks: list[str] | None = None,
    audit_path: Path | None = None,
) -> FastAPI:
    app = FastAPI(title="Gigahistoria Operations Console", version="1.0.0")
    app.state.session_token = session_token
    app.state.session_expires_at = session_expires_at
    app.state.allowed_client_networks = tuple(
        ipaddress.ip_network(value, strict=False) for value in (allowed_client_networks or [])
    )
    app.state.auth_failures = {}
    app.state.audit_path = audit_path
    app.state.audit_lock = threading.Lock()
    app.state.store = ControlStore()
    app.state.runner = JobRunner(app.state.store)

    def client_ip(request: Request) -> str:
        return request.client.host if request.client else "unknown"

    def client_is_allowed(request: Request) -> bool:
        if not request.app.state.allowed_client_networks:
            return True
        try:
            address = ipaddress.ip_address(client_ip(request))
        except ValueError:
            return False
        return any(address in network for network in request.app.state.allowed_client_networks)

    @app.middleware("http")
    async def security_headers_and_audit(request: Request, call_next):
        started = time.perf_counter()
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        if request.app.state.audit_path and request.url.path.startswith("/api"):
            event = {
                "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "client_ip": client_ip(request),
                "method": request.method,
                "path": request.url.path,
                "status_code": response.status_code,
                "duration_ms": round((time.perf_counter() - started) * 1000),
            }
            path = request.app.state.audit_path
            with request.app.state.audit_lock:
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(event, ensure_ascii=False) + "\n")
        return response

    async def require_session(request: Request) -> None:
        if not client_is_allowed(request):
            raise HTTPException(status_code=403, detail="Client network is not allowed")
        if request.app.state.session_expires_at:
            now = datetime.now(timezone.utc)
            expires_at = request.app.state.session_expires_at
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=timezone.utc)
            if now >= expires_at:
                raise HTTPException(status_code=401, detail="Session expired; restart the console")

        address = client_ip(request)
        now_monotonic = time.monotonic()
        recent = [
            value
            for value in request.app.state.auth_failures.get(address, [])
            if now_monotonic - value < 300
        ]
        request.app.state.auth_failures[address] = recent
        if len(recent) >= 5:
            raise HTTPException(status_code=429, detail="Too many failed authentication attempts")

        token = request.headers.get("X-Session-Token", "")
        if not token or not secrets.compare_digest(token, request.app.state.session_token):
            recent.append(now_monotonic)
            raise HTTPException(status_code=401, detail="本地会话已失效，请重新启动控制台")
        request.app.state.auth_failures.pop(address, None)

    async def require_contributor(request: Request) -> dict[str, Any]:
        if not client_is_allowed(request):
            raise HTTPException(status_code=403, detail="Client network is not allowed")
        address = "contributor:" + client_ip(request)
        now_monotonic = time.monotonic()
        recent = [
            value
            for value in request.app.state.auth_failures.get(address, [])
            if now_monotonic - value < 300
        ]
        request.app.state.auth_failures[address] = recent
        if len(recent) >= 5:
            raise HTTPException(status_code=429, detail="Too many failed authentication attempts")
        token = request.headers.get("X-Contributor-Token", "")
        contributor = request.app.state.store.authenticate_contributor(token_hash(token)) if token else None
        if not contributor:
            recent.append(now_monotonic)
            raise HTTPException(status_code=401, detail="贡献者凭据无效或已停用")
        request.app.state.auth_failures.pop(address, None)
        return contributor

    api = APIRouter(prefix="/api", dependencies=[Depends(require_session)])
    contributor_api = APIRouter(prefix="/api/contributor")

    def preview(operation: str, payload: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
        response = app.state.store.create_preview(
            operation,
            payload,
            result,
            vault_fingerprint(),
        )
        response["impact_count"] = _impact(result)
        return response

    def consume(
        operation: str,
        payload: dict[str, Any],
        preview_token: str,
        accepted: bool,
        impact_count: int,
    ) -> dict[str, Any]:
        if not accepted:
            raise HTTPException(status_code=400, detail="必须确认预演结果")
        try:
            result = app.state.store.require_preview(
                preview_token,
                operation,
                payload,
                vault_fingerprint(),
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if _impact(result) != impact_count:
            raise HTTPException(status_code=409, detail="影响数量与预演不一致")
        try:
            app.state.store.consume_preview(preview_token)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return result

    @api.get("/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "version": app.version,
            "ui_built": (UI_DIST / "index.html").exists(),
            "stages": len(PIPELINE_STAGES),
        }

    @api.get("/scopes/sources")
    def sources() -> list[dict[str, Any]]:
        return list_sources()

    @api.post("/contributors")
    def contributor_create(request: ContributorCreateRequest) -> dict[str, Any]:
        token = new_contributor_token()
        contributor = app.state.store.create_contributor(request.display_name.strip(), token_hash(token))
        app.state.store.audit("contributor.create", {"contributor_id": contributor["contributor_id"]}, "created")
        return {**contributor, "access_token": token, "access_path": f"/submit?token={token}"}

    @api.get("/contributors")
    def contributors() -> list[dict[str, Any]]:
        return app.state.store.list_contributors()

    @api.post("/contributors/{contributor_id}/disable")
    def contributor_disable(contributor_id: str) -> dict[str, Any]:
        if not app.state.store.set_contributor_status(contributor_id, "disabled"):
            raise HTTPException(status_code=404, detail="贡献者不存在")
        app.state.store.audit("contributor.disable", {"contributor_id": contributor_id}, "disabled")
        return {"contributor_id": contributor_id, "status": "disabled"}

    @api.get("/submissions")
    def admin_submissions() -> list[dict[str, Any]]:
        return app.state.store.list_submissions()

    @api.post("/submissions/{submission_id}/accept-preview")
    def submission_accept_preview(submission_id: str, request: SubmissionDecisionRequest) -> dict[str, Any]:
        payload = {"submission_id": submission_id, **request.model_dump()}
        try:
            result = acceptance_preview(app.state.store, submission_id)
        except SubmissionError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return preview("submission.accept", payload, result)

    @api.post("/submissions/{submission_id}/accept")
    def submission_accept(submission_id: str, request: SubmissionDecisionExecute) -> dict[str, str]:
        payload = {"submission_id": submission_id, **_payload(request, "preview_token", "accepted", "impact_count")}
        consume("submission.accept", payload, request.preview_token, request.accepted, request.impact_count)
        return {
            "job_id": app.state.runner.submit(
                "submission.accept",
                payload,
                lambda: accept_submission(app.state.store, submission_id, request.reviewer, request.decision_note),
            )
        }

    @api.post("/submissions/{submission_id}/reject-preview")
    def submission_reject_preview(submission_id: str, request: SubmissionDecisionRequest) -> dict[str, Any]:
        row = app.state.store.get_submission(submission_id)
        if not row or row["status"] not in {"pending_acceptance", "machine_check_failed"}:
            raise HTTPException(status_code=400, detail="当前提交不能驳回")
        payload = {"submission_id": submission_id, **request.model_dump()}
        return preview("submission.reject", payload, {"submission_id": submission_id, "changed": 1})

    @api.post("/submissions/{submission_id}/reject")
    def submission_reject(submission_id: str, request: SubmissionDecisionExecute) -> dict[str, str]:
        payload = {"submission_id": submission_id, **_payload(request, "preview_token", "accepted", "impact_count")}
        consume("submission.reject", payload, request.preview_token, request.accepted, request.impact_count)
        return {
            "job_id": app.state.runner.submit(
                "submission.reject",
                payload,
                lambda: reject_submission(app.state.store, submission_id, request.reviewer, request.decision_note),
            )
        }

    @contributor_api.get("/me")
    def contributor_me(contributor: dict[str, Any] = Depends(require_contributor)) -> dict[str, Any]:
        return contributor

    @contributor_api.get("/submissions")
    def contributor_submissions(contributor: dict[str, Any] = Depends(require_contributor)) -> list[dict[str, Any]]:
        return app.state.store.list_submissions(contributor["contributor_id"])

    @contributor_api.post("/submissions")
    def contributor_submit(
        metadata_json: str = Form(...),
        file: UploadFile = File(...),
        contributor: dict[str, Any] = Depends(require_contributor),
    ) -> dict[str, Any]:
        try:
            metadata = json.loads(metadata_json)
            if not isinstance(metadata, dict):
                raise ValueError
        except (json.JSONDecodeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail="提交元数据必须是 JSON 对象") from exc
        try:
            row = create_submission(
                app.state.store, contributor, file.filename or "", file.content_type or "", file.file, metadata
            )
        except SubmissionError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        app.state.store.audit(
            "submission.upload",
            {"submission_id": row["submission_id"], "contributor_id": contributor["contributor_id"]},
            row["status"],
        )
        return row

    @contributor_api.post("/submissions/{submission_id}/withdraw")
    def contributor_withdraw(
        submission_id: str,
        contributor: dict[str, Any] = Depends(require_contributor),
    ) -> dict[str, Any]:
        try:
            row = withdraw_submission(app.state.store, submission_id, contributor["contributor_id"])
        except SubmissionError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        app.state.store.audit(
            "submission.withdraw",
            {"submission_id": submission_id, "contributor_id": contributor["contributor_id"]},
            "withdrawn",
        )
        return row

    @api.get("/scopes/chapters")
    def chapters(source: str) -> list[dict[str, Any]]:
        return list_chapters(source)

    @api.get("/dashboard")
    def dashboard_route(source: str = "", chapter: str = "") -> dict[str, Any]:
        return dashboard(source, chapter)

    @api.post("/generation/{kind}/preview")
    def generation_preview(kind: str, request: GenerationRequest) -> dict[str, Any]:
        payload = request.model_dump()
        try:
            result = preview_generation(kind, **payload)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return preview(f"generation.{kind}", payload, result)

    @api.post("/generation/{kind}/execute")
    def generation_execute(kind: str, request: GenerationExecute) -> dict[str, str]:
        payload = _payload(request, "preview_token", "accepted", "impact_count")
        consume(
            f"generation.{kind}",
            payload,
            request.preview_token,
            request.accepted,
            request.impact_count,
        )
        job_id = app.state.runner.submit(
            f"generation.{kind}",
            payload,
            lambda: execute_generation(kind, **payload),
        )
        return {"job_id": job_id}

    @api.post("/validation/local")
    def validation_local() -> dict[str, Any]:
        return validate_local()

    @api.get("/evidence-scopes")
    def evidence_scopes() -> list[dict[str, Any]]:
        return list_evidence_scopes()

    @api.post("/evidence-scopes/preview")
    def evidence_scope_preview(request: EvidenceScopeRequest) -> dict[str, Any]:
        payload = request.model_dump()
        try:
            result = preview_evidence_scope(request.definition)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return preview("evidence.scope", payload, result)

    @api.post("/evidence-scopes/execute")
    def evidence_scope_execute(request: EvidenceScopeExecute) -> dict[str, str]:
        payload = _payload(request, "preview_token", "accepted", "impact_count")
        consume("evidence.scope", payload, request.preview_token, request.accepted, request.impact_count)
        job_id = app.state.runner.submit(
            "evidence.scope",
            payload,
            lambda: execute_evidence_scope(payload["definition"]),
        )
        return {"job_id": job_id}

    @api.post("/evidence/{action}/preview")
    def evidence_action_preview(action: str, request: EvidenceActionRequest) -> dict[str, Any]:
        payload = request.model_dump()
        try:
            result = preview_evidence_action(action, payload)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return preview(f"evidence.{action}", payload, result)

    @api.post("/evidence/{action}/execute")
    def evidence_action_execute(action: str, request: EvidenceActionExecute) -> dict[str, str]:
        payload = _payload(request, "preview_token", "accepted", "impact_count")
        consume(f"evidence.{action}", payload, request.preview_token, request.accepted, request.impact_count)
        job_id = app.state.runner.submit(
            f"evidence.{action}",
            payload,
            lambda: execute_evidence_action(action, payload),
        )
        return {"job_id": job_id}

    @api.get("/review-plans")
    def review_plans(source: str = "", chapter: str = "") -> list[dict[str, Any]]:
        return list_review_plans(source, chapter)

    @api.get("/review-plans/{plan_id}")
    def review_plan_detail(plan_id: str) -> dict[str, Any]:
        try:
            return read_plan(plan_id)
        except Exception as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @api.post("/review-plans/preview")
    def review_plan_preview(request: ReviewPlanRequest) -> dict[str, Any]:
        payload = request.model_dump()
        try:
            result = preview_review_plan(payload)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return preview("review.plan", payload, result)

    @api.post("/review-plans/execute")
    def review_plan_execute(request: ReviewPlanExecute) -> dict[str, str]:
        payload = _payload(request, "preview_token", "accepted", "impact_count")
        consume("review.plan", payload, request.preview_token, request.accepted, request.impact_count)

        def run() -> dict[str, Any]:
            plan = execute_review_plan(payload)
            return {
                "plan_id": plan["plan_id"],
                "object_count": plan["object_count"],
                "batch_count": len(plan["batches"]),
            }

        return {"job_id": app.state.runner.submit("review.plan", payload, run)}

    @api.post("/review-plans/{plan_id}/{action}-preview")
    def review_plan_action_preview(
        plan_id: str,
        action: str,
        request: ReviewActionRequest,
    ) -> dict[str, Any]:
        payload = {"plan_id": plan_id, "action": action, **request.model_dump()}
        try:
            result = review_action_preview(
                plan_id, action, request.batches, request.reviewer_id
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return preview(f"review.{action}", payload, result)

    @api.post("/review-plans/{plan_id}/{action}")
    def review_plan_action_execute(
        plan_id: str,
        action: str,
        request: ReviewActionExecute,
    ) -> dict[str, str]:
        action_payload = _payload(request, "preview_token", "accepted", "impact_count")
        payload = {"plan_id": plan_id, "action": action, **action_payload}
        consume(f"review.{action}", payload, request.preview_token, request.accepted, request.impact_count)
        job_id = app.state.runner.submit(
            f"review.{action}",
            payload,
            lambda: execute_review_action(
                plan_id,
                action,
                request.batches,
                request.reviewer_id,
            ),
        )
        return {"job_id": job_id}

    @api.get("/history")
    def history(limit: int = 100) -> list[dict[str, Any]]:
        return list_history(min(max(limit, 1), 500))

    @api.post("/maintenance/{action}/preview")
    def maintenance_action_preview(action: str, request: MaintenanceRequest) -> dict[str, Any]:
        payload = request.model_dump()
        try:
            result = maintenance_preview(action, payload)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return preview(f"maintenance.{action}", payload, result)

    @api.post("/maintenance/{action}/execute")
    def maintenance_action_execute(action: str, request: MaintenanceExecute) -> dict[str, str]:
        payload = _payload(request, "preview_token", "accepted", "impact_count")
        consume(f"maintenance.{action}", payload, request.preview_token, request.accepted, request.impact_count)
        return {
            "job_id": app.state.runner.submit(
                f"maintenance.{action}",
                payload,
                lambda: execute_maintenance(action, payload),
            )
        }

    @api.get("/jobs")
    def jobs(limit: int = 30) -> list[dict[str, Any]]:
        return app.state.store.list_jobs(min(max(limit, 1), 200))

    @api.get("/jobs/{job_id}")
    def job(job_id: str) -> dict[str, Any]:
        result = app.state.store.get_job(job_id)
        if not result:
            raise HTTPException(status_code=404, detail="任务不存在")
        result["events"] = app.state.store.events_after(job_id)
        return result

    @api.get("/jobs/{job_id}/events")
    async def job_events(job_id: str, after: int = 0) -> StreamingResponse:
        async def stream():
            cursor = after
            while True:
                events = app.state.store.events_after(job_id, cursor)
                for event in events:
                    cursor = event["event_seq"]
                    yield f"id: {cursor}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"
                current = app.state.store.get_job(job_id)
                if not current or current["state"] in {"completed", "failed"}:
                    yield "event: done\ndata: {}\n\n"
                    break
                await asyncio.sleep(0.5)

        return StreamingResponse(stream(), media_type="text/event-stream")

    app.include_router(api)
    app.include_router(contributor_api)
    if (UI_DIST / "assets").exists():
        app.mount("/assets", StaticFiles(directory=UI_DIST / "assets"), name="assets")

    @app.get("/")
    def index() -> FileResponse:
        index_path = UI_DIST / "index.html"
        if not index_path.exists():
            raise HTTPException(status_code=503, detail="UI 尚未构建，请运行 npm run build")
        return FileResponse(index_path)

    @app.get("/submit")
    def submission_portal() -> FileResponse:
        index_path = UI_DIST / "index.html"
        if not index_path.exists():
            raise HTTPException(status_code=503, detail="UI 尚未构建，请运行 npm run build")
        return FileResponse(index_path)

    return app
