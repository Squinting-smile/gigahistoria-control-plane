"""FastAPI application for the Gigahistoria local operations console."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import secrets
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from fastapi import (
    APIRouter,
    Depends,
    FastAPI,
    File,
    Form,
    HTTPException,
    Request,
    UploadFile,
)
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.control_store import ControlStore, set_audit_actor
from app.job_runner import JobRunner
from app.services import (
    dashboard,
    entity_governance,
    execute_entity_merge_plan,
    execute_evidence_action,
    execute_evidence_scope,
    execute_generation,
    execute_maintenance,
    execute_resubmit,
    execute_review_action,
    execute_review_plan,
    execute_revision,
    list_audit_snapshots,
    list_chapters,
    list_evidence_scopes,
    list_history,
    list_import_batches,
    list_raw_sources,
    list_review_plans,
    list_reviewers,
    list_revision_queues,
    list_sources,
    maintenance_preview,
    preview_evidence_action,
    preview_evidence_scope,
    preview_entity_merge_plan,
    preview_generation,
    preview_resubmit,
    preview_review_plan,
    preview_revision,
    review_action_preview,
    validate_feishu_review_base,
    validate_local,
    vault_fingerprint,
    workflow_readiness,
    workflow_guidance,
)
from app.submission_service import (
    SubmissionError,
    accept_submission,
    acceptance_preview,
    confirm_submission_metadata,
    create_local_source_upload,
    create_submission,
    new_contributor_token,
    purge_preview,
    purge_submission_files,
    removal_preview,
    remove_accepted_submission,
    reject_submission,
    submission_quota,
    token_hash,
    withdraw_submission,
)
from app.system_service import (
    preview_database_config,
    preview_instance_config,
    runtime_capabilities,
    save_database_config,
    save_instance_config,
    system_configuration,
)
from element_ai_workflow import (
    ElementAIError,
    list_ai_runs,
    model_configuration,
    preview_ai_extraction,
    run_ai_extraction,
    save_model_configuration,
    test_model_connection,
    test_profile_connection,
)
from feishu_setup import configure_review_base, discover_review_base
from database_backup import create_backup, preview_backup, preview_restore, restore_to_copy
from support_bundle import create_support_bundle, preview_support_bundle
from model_library import (
    ModelLibraryError,
    create_profile,
    delete_profile,
    library_state,
    save_binding,
    update_profile,
    workflow_configuration,
)
from review_workflow import read_plan
from reviewer_directory import (
    disable_reviewer,
    resolve_feishu_reviewer,
    save_reviewer,
    search_feishu_reviewers,
)
from relation_ai_workflow import list_relation_runs
from settings import APP_VERSION, PIPELINE_STAGES, resource_path
from source_catalog import save_source_entry

UI_DIST = resource_path("ui", "dist")


class GenerationRequest(BaseModel):
    source: str = ""
    chapter: str = ""
    limit: int | None = Field(default=None, ge=1)
    batch_name: str = ""
    source_scope: str = ""
    description: str = ""
    selected_sources: list[str] | None = None
    selected_candidate_ids: list[str] | None = None
    include_in_base_sources: list[str] | None = None
    traceability_sources: list[str] | None = None
    target_chapter: str = ""
    ingestion_batch_id: str = ""


class GenerationExecute(GenerationRequest):
    preview_token: str
    accepted: bool
    impact_count: int = Field(ge=0)


class SourceProfileRequest(BaseModel):
    author: str
    period: str
    classification: str
    genre: str
    responsibility: str
    dynasty: str = "UNK"
    independence_group: str = ""
    edition: str = "待定"
    publisher: str = "待定"
    publication_year: int = Field(default=0, ge=0)
    language: str = "zh-Hant"
    license_type: str = "unknown"
    access_level: str = "open"
    bibliographic_note: str = ""


class SourceUploadMetadataRequest(BaseModel):
    title: str = Field(min_length=1, max_length=120)
    author: str = Field(default="待定", max_length=120)
    dynasty_or_period: str = Field(default="待定", max_length=80)
    edition: str = Field(default="待定", max_length=200)
    chapter_scope: str = Field(default="全书", max_length=200)
    source_note: str = Field(default="", max_length=2000)
    source_classification: str = "U_待分类"
    license_type: str = Field(default="unknown", max_length=60)
    copyright_confirmed: bool = False
    content_suitability_confirmed: bool = False


class InstanceConfigRequest(BaseModel):
    database_home: str = Field(min_length=1, max_length=1000)
    feishu_mode: str = Field(pattern="^(disabled|lark_cli)$")
    feishu_config_path: str = Field(default="", max_length=1000)


class InstanceConfigExecute(InstanceConfigRequest):
    preview_token: str
    accepted: bool
    impact_count: int = Field(ge=0)


class DatabaseConfigRequest(BaseModel):
    database_home: str = Field(min_length=1, max_length=1000)


class DatabaseConfigExecute(DatabaseConfigRequest):
    preview_token: str
    accepted: bool
    impact_count: int = Field(ge=0)


class EntityMergePlanRequest(BaseModel):
    source: str = ""
    chapter: str = ""
    batch_size: int = Field(default=500, ge=1, le=500)
    candidate_ids: list[str] = Field(default_factory=list)


class EntityMergePlanExecute(EntityMergePlanRequest):
    preview_token: str
    accepted: bool
    impact_count: int = Field(ge=0)


class FeishuWizardRequest(BaseModel):
    base_url: str = Field(min_length=10, max_length=1000)


class FeishuWizardExecute(FeishuWizardRequest):
    preview_token: str
    accepted: bool
    impact_count: int = Field(ge=0)


class DatabaseBackupRequest(BaseModel):
    destination_root: str = Field(min_length=1, max_length=1000)


class DatabaseBackupExecute(DatabaseBackupRequest):
    preview_token: str
    accepted: bool
    impact_count: int = Field(ge=0)


class DatabaseRestoreRequest(BaseModel):
    backup_path: str = Field(min_length=1, max_length=1000)
    destination: str = Field(min_length=1, max_length=1000)


class DatabaseRestoreExecute(DatabaseRestoreRequest):
    preview_token: str
    accepted: bool
    impact_count: int = Field(ge=0)


class SupportBundleRequest(BaseModel):
    destination_root: str = Field(min_length=1, max_length=1000)


class SupportBundleExecute(SupportBundleRequest):
    preview_token: str
    accepted: bool
    impact_count: int = Field(ge=0)


class ElementModelConfig(BaseModel):
    slot: str
    provider: str = "other"
    base_url: str
    model: str
    api_key_env: str = ""
    api_key: str = ""
    timeout_seconds: int = Field(default=90, ge=10, le=600)


class ElementModelsRequest(BaseModel):
    models: list[ElementModelConfig]


class ModelProfileRequest(BaseModel):
    name: str
    provider: str = "other"
    base_url: str
    model: str
    api_key_env: str = ""
    api_key: str = ""
    timeout_seconds: int = Field(default=90, ge=10, le=600)


class ModelBindingRequest(BaseModel):
    model1: str
    model2: str


class ElementExtractionRequest(BaseModel):
    source: str
    chapter: str
    limit: int | None = Field(default=None, ge=1)


class ElementExtractionExecute(ElementExtractionRequest):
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
    stage: str = ""
    chapter_id: str = ""
    reason: str = ""


class RevisionRequest(BaseModel):
    note: str = Field(default="", max_length=4000)
    field_updates: dict[str, Any] = Field(default_factory=dict)
    body: str | None = None


class RevisionExecute(RevisionRequest):
    preview_token: str
    accepted: bool
    impact_count: int = Field(ge=0)


class MaintenanceExecute(MaintenanceRequest):
    preview_token: str
    accepted: bool
    impact_count: int = Field(ge=0)


class ContributorCreateRequest(BaseModel):
    display_name: str = Field(min_length=1, max_length=80)


class OperatorCreateRequest(BaseModel):
    display_name: str = Field(min_length=1, max_length=80)
    role: str = Field(pattern="^(operator|review_manager|viewer)$")


class ReviewerSaveRequest(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    open_id: str = Field(pattern=r"^ou_[A-Za-z0-9_-]+$")


class SubmissionDecisionRequest(BaseModel):
    reviewer: str = Field(default="admin", min_length=1, max_length=80)
    decision_note: str = Field(default="", max_length=2000)
    content_suitability_confirmed: bool = False


class SubmissionDecisionExecute(SubmissionDecisionRequest):
    preview_token: str
    accepted: bool
    impact_count: int = Field(ge=0)


def _payload(model: BaseModel, *exclude: str) -> dict[str, Any]:
    return model.model_dump(exclude=set(exclude))


def _impact(result: dict[str, Any]) -> int:
    preferred = (
        "object_count",
        "file_count",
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


def _rotate_audit_log(path: Path, max_bytes: int = 10 * 1024 * 1024, keep: int = 5) -> None:
    if not path.is_file() or path.stat().st_size < max_bytes:
        return
    oldest = path.with_name(f"{path.name}.{keep}")
    oldest.unlink(missing_ok=True)
    for index in range(keep - 1, 0, -1):
        source = path.with_name(f"{path.name}.{index}")
        if source.exists():
            source.replace(path.with_name(f"{path.name}.{index + 1}"))
    path.replace(path.with_name(f"{path.name}.1"))


def create_app(
    session_token: str,
    *,
    session_expires_at: datetime | None = None,
    allowed_client_networks: list[str] | None = None,
    audit_path: Path | None = None,
) -> FastAPI:
    app = FastAPI(title="Gigahistoria Operations Console", version=APP_VERSION)
    app.state.session_token = session_token
    app.state.session_expires_at = session_expires_at
    app.state.allowed_client_networks = tuple(
        ipaddress.ip_network(value, strict=False)
        for value in (allowed_client_networks or [])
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
        return any(
            address in network for network in request.app.state.allowed_client_networks
        )

    def require_loopback(request: Request) -> None:
        try:
            address = ipaddress.ip_address(client_ip(request))
        except ValueError as exc:
            raise HTTPException(status_code=403, detail="无法确认本机来源") from exc
        if not address.is_loopback:
            raise HTTPException(
                status_code=403,
                detail="数据库启动配置只能在运行服务的本机修改",
            )

    def require_feishu_capability(
        actor_role: str = "", capability: str = "feishu_available"
    ) -> None:
        capabilities = runtime_capabilities(actor_role)
        if not capabilities.get(capability):
            reason = (
                str(capabilities.get(f"{capability}_reason") or "")
                or "；".join(capabilities["feishu_reasons"])
                or "飞书能力当前不可用"
            )
            raise HTTPException(status_code=409, detail=reason)

    def write_access_audit(request: Request, status_code: int, started: float) -> None:
        if not request.app.state.audit_path or not request.url.path.startswith("/api"):
            return
        actor = getattr(request.state, "actor", {})
        event = {
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "client_ip": client_ip(request),
            "actor_id": str(actor.get("actor_id") or "unauthenticated"),
            "actor_role": str(actor.get("actor_role") or ""),
            "method": request.method,
            "path": request.url.path,
            "status_code": status_code,
            "duration_ms": round((time.perf_counter() - started) * 1000),
        }
        path = request.app.state.audit_path
        with request.app.state.audit_lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            _rotate_audit_log(path)
            with path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(event, ensure_ascii=False) + "\n")

    @app.middleware("http")
    async def security_headers_and_audit(request: Request, call_next):
        started = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            write_access_audit(request, 500, started)
            raise
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        write_access_audit(request, response.status_code, started)
        return response

    def authorize_actor(request: Request, actor: dict[str, str]) -> None:
        role = actor["actor_role"]
        path = request.url.path
        method = request.method.upper()
        admin_only = (
            path.startswith("/api/operators")
            or path.startswith("/api/reviewers/search")
            or (path.startswith("/api/reviewers") and method not in {"GET", "HEAD"})
            or (path.startswith("/api/contributors") and method not in {"GET", "HEAD"})
            or (path.startswith("/api/system/") and method not in {"GET", "HEAD"})
            or "/purge" in path
            or path.startswith("/api/maintenance/rollback")
        )
        if admin_only and role != "admin":
            raise HTTPException(status_code=403, detail="该操作仅限系统管理员")
        if role == "viewer" and method not in {"GET", "HEAD"}:
            raise HTTPException(status_code=403, detail="只读账号不能执行写操作")
        if role == "review_manager" and method not in {"GET", "HEAD"}:
            allowed = (
                path.startswith("/api/review-plans")
                or path.startswith("/api/review-revisions")
                or path == "/api/validation/feishu"
            )
            if not allowed:
                raise HTTPException(status_code=403, detail="审核管理员无权执行该业务操作")

    async def require_session(request: Request) -> dict[str, str]:
        if not client_is_allowed(request):
            raise HTTPException(status_code=403, detail="Client network is not allowed")
        if request.app.state.session_expires_at:
            now = datetime.now(timezone.utc)
            expires_at = request.app.state.session_expires_at
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=timezone.utc)
            if now >= expires_at:
                raise HTTPException(
                    status_code=401, detail="Session expired; restart the console"
                )

        token = request.headers.get("X-Session-Token", "")
        address = client_ip(request)
        actor: dict[str, str] | None = None
        if token and secrets.compare_digest(token, request.app.state.session_token):
            name = os.environ.get("GIGAHISTORIA_OPERATOR_NAME", "local_admin").strip() or "local_admin"
            actor = {
                "actor_id": "local_admin",
                "actor_name": name,
                "actor_role": "admin",
            }
        elif token:
            operator = request.app.state.store.authenticate_operator(token_hash(token))
            if operator:
                actor = {
                    "actor_id": str(operator["operator_id"]),
                    "actor_name": str(operator["display_name"]),
                    "actor_role": str(operator["role"]),
                }
        if actor:
            request.app.state.auth_failures.pop(address, None)
            request.state.actor = actor
            set_audit_actor(actor)
            authorize_actor(request, actor)
            return actor

        now_monotonic = time.monotonic()
        recent = [
            value
            for value in request.app.state.auth_failures.get(address, [])
            if now_monotonic - value < 300
        ]
        request.app.state.auth_failures[address] = recent
        if len(recent) >= 5:
            raise HTTPException(
                status_code=429, detail="Too many failed authentication attempts"
            )

        recent.append(now_monotonic)
        raise HTTPException(status_code=401, detail="本地会话已失效，请重新启动控制台")

    async def require_contributor(request: Request) -> dict[str, Any]:
        if not client_is_allowed(request):
            raise HTTPException(status_code=403, detail="Client network is not allowed")
        address = "contributor:" + client_ip(request)
        token = request.headers.get("X-Contributor-Token", "")
        contributor = (
            request.app.state.store.authenticate_contributor(token_hash(token))
            if token
            else None
        )
        if contributor:
            request.app.state.auth_failures.pop(address, None)
            return contributor

        now_monotonic = time.monotonic()
        recent = [
            value
            for value in request.app.state.auth_failures.get(address, [])
            if now_monotonic - value < 300
        ]
        request.app.state.auth_failures[address] = recent
        if len(recent) >= 5:
            raise HTTPException(
                status_code=429, detail="Too many failed authentication attempts"
            )
        recent.append(now_monotonic)
        raise HTTPException(status_code=401, detail="贡献者凭据无效或已停用")

    api = APIRouter(prefix="/api", dependencies=[Depends(require_session)])
    contributor_api = APIRouter(prefix="/api/contributor")

    def preview(
        operation: str, payload: dict[str, Any], result: dict[str, Any]
    ) -> dict[str, Any]:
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
    ) -> str:
        if not accepted:
            raise HTTPException(status_code=400, detail="必须确认预演结果")
        try:
            current_input_hash = vault_fingerprint()
            result = app.state.store.require_preview(
                preview_token,
                operation,
                payload,
                current_input_hash,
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
        return current_input_hash

    def submit_confirmed(
        operation: str,
        payload: dict[str, Any],
        function: Callable[[], dict[str, Any]],
        confirmed_input_hash: str,
    ) -> str:
        return app.state.runner.submit(
            operation,
            payload,
            function,
            expected_input_hash=confirmed_input_hash,
            input_hash_provider=vault_fingerprint,
        )

    @api.get("/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "version": app.version,
            "ui_built": (UI_DIST / "index.html").exists(),
            "stages": len(PIPELINE_STAGES),
        }

    @api.get("/operator")
    def operator(request: Request) -> dict[str, str]:
        actor = dict(request.state.actor)
        actor["name"] = actor["actor_name"]
        actor["role"] = actor["actor_role"]
        return actor

    @api.get("/scopes/sources")
    def sources() -> list[dict[str, Any]]:
        return list_sources()

    @api.get("/scopes/raw-sources")
    def raw_sources() -> list[dict[str, Any]]:
        return list_raw_sources()

    @api.post("/source-uploads")
    def source_upload(
        file: UploadFile = File(...),
        upload_session_id: str = Form(default=""),
    ) -> dict[str, Any]:
        try:
            row = create_local_source_upload(
                app.state.store,
                file.filename or "",
                file.content_type or "",
                file.file,
                upload_session_id,
            )
        except SubmissionError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        app.state.store.audit(
            "source_upload.parse",
            {"submission_id": row["submission_id"], "original_name": row["original_name"]},
            row["status"],
        )
        return row

    @api.put("/source-uploads/{submission_id}/metadata")
    def source_upload_metadata(
        submission_id: str,
        request: SourceUploadMetadataRequest,
    ) -> dict[str, Any]:
        try:
            row = confirm_submission_metadata(
                app.state.store,
                submission_id,
                request.model_dump(),
            )
        except SubmissionError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        app.state.store.audit(
            "source_upload.metadata_confirm",
            {"submission_id": submission_id, "title": row["metadata"]["title"]},
            "confirmed",
        )
        return row

    @api.get("/ingestion-batches")
    def ingestion_batches() -> list[dict[str, Any]]:
        return list_import_batches()

    @api.put("/source-profiles/{title}")
    def source_profile_update(title: str, request: SourceProfileRequest) -> dict[str, Any]:
        try:
            result = save_source_entry(title, request.model_dump())
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        app.state.store.audit("source_profile.update", {"title": title}, "saved")
        return result

    @api.get("/reviewers")
    def reviewers() -> list[dict[str, str]]:
        return list_reviewers()

    @api.get("/reviewers/search")
    def reviewer_search(query: str, request: Request) -> list[dict[str, str]]:
        actor = request.state.actor
        require_feishu_capability(actor["actor_role"], "reviewer_search")
        try:
            return search_feishu_reviewers(query)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @api.post("/reviewers")
    def reviewer_save(request: ReviewerSaveRequest) -> dict[str, str]:
        try:
            verified = resolve_feishu_reviewer(request.open_id)
            result = save_reviewer(verified["name"], verified["open_id"])
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        app.state.store.audit("reviewer.save", {"open_id": request.open_id}, "saved")
        return result

    @api.post("/reviewers/{open_id}/disable")
    def reviewer_disable(open_id: str) -> dict[str, str]:
        if not disable_reviewer(open_id):
            raise HTTPException(status_code=404, detail="审核人不存在")
        app.state.store.audit("reviewer.disable", {"open_id": open_id}, "disabled")
        return {"open_id": open_id, "status": "disabled"}

    @api.post("/operators")
    def operator_create(request: OperatorCreateRequest) -> dict[str, Any]:
        token = new_contributor_token()
        operator = app.state.store.create_operator(
            request.display_name.strip(), request.role, token_hash(token)
        )
        app.state.store.audit(
            "operator.create",
            {"operator_id": operator["operator_id"], "role": operator["role"]},
            "created",
        )
        return {
            **operator,
            "access_token": token,
            "access_path": f"/?token={token}",
        }

    @api.get("/operators")
    def operators() -> list[dict[str, Any]]:
        return app.state.store.list_operators()

    @api.post("/operators/{operator_id}/disable")
    def operator_disable(operator_id: str) -> dict[str, Any]:
        if not app.state.store.set_operator_status(operator_id, "disabled"):
            raise HTTPException(status_code=404, detail="操作员不存在")
        app.state.store.audit(
            "operator.disable", {"operator_id": operator_id}, "disabled"
        )
        return {"operator_id": operator_id, "status": "disabled"}

    @api.post("/contributors")
    def contributor_create(request: ContributorCreateRequest) -> dict[str, Any]:
        token = new_contributor_token()
        contributor = app.state.store.create_contributor(
            request.display_name.strip(), token_hash(token)
        )
        app.state.store.audit(
            "contributor.create",
            {"contributor_id": contributor["contributor_id"]},
            "created",
        )
        return {
            **contributor,
            "access_token": token,
            "access_path": f"/submit?token={token}",
        }

    @api.get("/contributors")
    def contributors() -> list[dict[str, Any]]:
        return app.state.store.list_contributors()

    @api.post("/contributors/{contributor_id}/disable")
    def contributor_disable(contributor_id: str) -> dict[str, Any]:
        if not app.state.store.set_contributor_status(contributor_id, "disabled"):
            raise HTTPException(status_code=404, detail="贡献者不存在")
        app.state.store.audit(
            "contributor.disable", {"contributor_id": contributor_id}, "disabled"
        )
        return {"contributor_id": contributor_id, "status": "disabled"}

    @api.get("/submissions")
    def admin_submissions() -> list[dict[str, Any]]:
        return app.state.store.list_submissions()

    @api.get("/submissions/{submission_id}/events")
    def submission_events(submission_id: str) -> list[dict[str, Any]]:
        if not app.state.store.get_submission(submission_id):
            raise HTTPException(status_code=404, detail="提交记录不存在")
        return app.state.store.list_submission_events(submission_id)

    @api.post("/submissions/{submission_id}/accept-preview")
    def submission_accept_preview(
        submission_id: str, request: SubmissionDecisionRequest
    ) -> dict[str, Any]:
        payload = {"submission_id": submission_id, **request.model_dump()}
        try:
            result = acceptance_preview(
                app.state.store,
                submission_id,
                request.content_suitability_confirmed,
            )
        except SubmissionError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return preview("submission.accept", payload, result)

    @api.post("/submissions/{submission_id}/accept")
    def submission_accept(
        submission_id: str, request: SubmissionDecisionExecute
    ) -> dict[str, str]:
        payload = {
            "submission_id": submission_id,
            **_payload(request, "preview_token", "accepted", "impact_count"),
        }
        confirmed_hash = consume(
            "submission.accept",
            payload,
            request.preview_token,
            request.accepted,
            request.impact_count,
        )
        return {
            "job_id": submit_confirmed(
                "submission.accept",
                payload,
                lambda: accept_submission(
                    app.state.store,
                    submission_id,
                    request.reviewer,
                    request.decision_note,
                    request.content_suitability_confirmed,
                ),
                confirmed_hash,
            )
        }

    @api.post("/submissions/{submission_id}/reject-preview")
    def submission_reject_preview(
        submission_id: str, request: SubmissionDecisionRequest
    ) -> dict[str, Any]:
        row = app.state.store.get_submission(submission_id)
        if not row or row["status"] not in {
            "pending_acceptance",
            "machine_check_failed",
        }:
            raise HTTPException(status_code=400, detail="当前提交不能驳回")
        payload = {"submission_id": submission_id, **request.model_dump()}
        return preview(
            "submission.reject", payload, {"submission_id": submission_id, "changed": 1}
        )

    @api.post("/submissions/{submission_id}/reject")
    def submission_reject(
        submission_id: str, request: SubmissionDecisionExecute
    ) -> dict[str, str]:
        payload = {
            "submission_id": submission_id,
            **_payload(request, "preview_token", "accepted", "impact_count"),
        }
        confirmed_hash = consume(
            "submission.reject",
            payload,
            request.preview_token,
            request.accepted,
            request.impact_count,
        )
        return {
            "job_id": submit_confirmed(
                "submission.reject",
                payload,
                lambda: reject_submission(
                    app.state.store,
                    submission_id,
                    request.reviewer,
                    request.decision_note,
                ),
                confirmed_hash,
            )
        }

    @api.post("/submissions/{submission_id}/remove-preview")
    def submission_remove_preview(
        submission_id: str, request: SubmissionDecisionRequest
    ) -> dict[str, Any]:
        payload = {"submission_id": submission_id, **request.model_dump()}
        try:
            result = removal_preview(app.state.store, submission_id)
        except SubmissionError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not result["can_execute"]:
            raise HTTPException(status_code=409, detail=result["blocker"])
        return preview("submission.remove", payload, result)

    @api.post("/submissions/{submission_id}/remove")
    def submission_remove(
        submission_id: str, request: SubmissionDecisionExecute
    ) -> dict[str, str]:
        payload = {
            "submission_id": submission_id,
            **_payload(request, "preview_token", "accepted", "impact_count"),
        }
        confirmed_hash = consume(
            "submission.remove",
            payload,
            request.preview_token,
            request.accepted,
            request.impact_count,
        )
        return {
            "job_id": submit_confirmed(
                "submission.remove",
                payload,
                lambda: remove_accepted_submission(
                    app.state.store,
                    submission_id,
                    request.reviewer,
                    request.decision_note,
                ),
                confirmed_hash,
            )
        }

    @api.post("/submissions/{submission_id}/purge-preview")
    def submission_purge_preview(
        submission_id: str, request: SubmissionDecisionRequest
    ) -> dict[str, Any]:
        payload = {"submission_id": submission_id, **request.model_dump()}
        try:
            result = purge_preview(app.state.store, submission_id)
        except SubmissionError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return preview("submission.purge", payload, result)

    @api.post("/submissions/{submission_id}/purge")
    def submission_purge(
        submission_id: str, request: SubmissionDecisionExecute
    ) -> dict[str, str]:
        payload = {
            "submission_id": submission_id,
            **_payload(request, "preview_token", "accepted", "impact_count"),
        }
        confirmed_hash = consume(
            "submission.purge",
            payload,
            request.preview_token,
            request.accepted,
            request.impact_count,
        )
        return {
            "job_id": submit_confirmed(
                "submission.purge",
                payload,
                lambda: purge_submission_files(
                    app.state.store,
                    submission_id,
                    request.reviewer,
                ),
                confirmed_hash,
            )
        }

    @contributor_api.get("/me")
    def contributor_me(
        contributor: dict[str, Any] = Depends(require_contributor),
    ) -> dict[str, Any]:
        return contributor

    @contributor_api.get("/submissions")
    def contributor_submissions(
        contributor: dict[str, Any] = Depends(require_contributor),
    ) -> list[dict[str, Any]]:
        return app.state.store.list_submissions(contributor["contributor_id"])

    @contributor_api.get("/quota")
    def contributor_quota(
        contributor: dict[str, Any] = Depends(require_contributor),
    ) -> dict[str, int]:
        return submission_quota(app.state.store, contributor["contributor_id"])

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
            raise HTTPException(
                status_code=400, detail="提交元数据必须是 JSON 对象"
            ) from exc
        try:
            row = create_submission(
                app.state.store,
                contributor,
                file.filename or "",
                file.content_type or "",
                file.file,
                metadata,
            )
        except SubmissionError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        app.state.store.audit(
            "submission.upload",
            {
                "submission_id": row["submission_id"],
                "contributor_id": contributor["contributor_id"],
            },
            row["status"],
        )
        return row

    @contributor_api.post("/submissions/{submission_id}/withdraw")
    def contributor_withdraw(
        submission_id: str,
        contributor: dict[str, Any] = Depends(require_contributor),
    ) -> dict[str, Any]:
        try:
            row = withdraw_submission(
                app.state.store, submission_id, contributor["contributor_id"]
            )
        except SubmissionError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        app.state.store.audit(
            "submission.withdraw",
            {
                "submission_id": submission_id,
                "contributor_id": contributor["contributor_id"],
            },
            "withdrawn",
        )
        return row

    @api.get("/scopes/chapters")
    def chapters(source: str) -> list[dict[str, Any]]:
        return list_chapters(source)

    @api.get("/dashboard")
    def dashboard_route(source: str = "", chapter: str = "") -> dict[str, Any]:
        result = dashboard(source, chapter)
        result["guidance"] = workflow_guidance(
            source,
            chapter,
            result["counts"],
            result["readiness"],
            result["plans"],
            result["generation_status"],
            result["evidence_scopes"],
            app.state.store.list_jobs(),
        )
        return result

    @api.get("/workflow-guidance")
    def workflow_guidance_route(source: str = "", chapter: str = "") -> dict[str, Any]:
        result = dashboard(source, chapter)
        return workflow_guidance(
            source,
            chapter,
            result["counts"],
            result["readiness"],
            result["plans"],
            result["generation_status"],
            result["evidence_scopes"],
            app.state.store.list_jobs(),
        )

    @api.get("/workflow/readiness")
    def readiness_route(source: str = "", chapter: str = "") -> dict[str, Any]:
        return workflow_readiness(source, chapter)

    @api.get("/element/models")
    def element_models() -> dict[str, Any]:
        return model_configuration()

    @api.put("/element/models")
    def element_models_save(request: ElementModelsRequest) -> dict[str, Any]:
        try:
            result = save_model_configuration(
                [row.model_dump() for row in request.models]
            )
        except (ElementAIError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        app.state.store.audit(
            "element.models.configure",
            {
                "models": [
                    {
                        key: value
                        for key, value in row.model_dump().items()
                        if key != "api_key"
                    }
                    for row in request.models
                ]
            },
            "configured",
        )
        return result

    @api.post("/element/models/{slot}/test")
    def element_model_test(slot: str) -> dict[str, Any]:
        try:
            return test_model_connection(slot)
        except ElementAIError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @api.get("/models/library")
    def models_library() -> dict[str, Any]:
        return library_state()

    @api.post("/models/library")
    def models_library_create(request: ModelProfileRequest) -> dict[str, Any]:
        payload = request.model_dump()
        try:
            result = create_profile(payload)
        except (ModelLibraryError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        app.state.store.audit(
            "models.library.create",
            {key: value for key, value in payload.items() if key != "api_key"},
            result["profile_id"],
        )
        return result

    @api.put("/models/library/{profile_id}")
    def models_library_update(
        profile_id: str, request: ModelProfileRequest
    ) -> dict[str, Any]:
        payload = request.model_dump()
        try:
            result = update_profile(profile_id, payload)
        except (ModelLibraryError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        app.state.store.audit(
            "models.library.update",
            {"profile_id": profile_id, **{key: value for key, value in payload.items() if key != "api_key"}},
            "updated",
        )
        return result

    @api.delete("/models/library/{profile_id}")
    def models_library_delete(profile_id: str) -> dict[str, Any]:
        try:
            delete_profile(profile_id)
        except ModelLibraryError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        app.state.store.audit(
            "models.library.delete", {"profile_id": profile_id}, "deleted"
        )
        return {"profile_id": profile_id, "deleted": True}

    @api.post("/models/library/{profile_id}/test")
    def models_library_test(profile_id: str) -> dict[str, Any]:
        try:
            return test_profile_connection(profile_id)
        except ElementAIError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @api.get("/models/workflows/{workflow}")
    def models_workflow(workflow: str) -> dict[str, Any]:
        try:
            return workflow_configuration(workflow)
        except ModelLibraryError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @api.put("/models/workflows/{workflow}")
    def models_workflow_save(
        workflow: str, request: ModelBindingRequest
    ) -> dict[str, Any]:
        payload = request.model_dump()
        try:
            result = save_binding(workflow, payload)
        except ModelLibraryError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        app.state.store.audit(
            "models.workflow.bind",
            {"workflow": workflow, **payload},
            "configured",
        )
        return result

    @api.get("/element/runs")
    def element_runs() -> list[dict[str, Any]]:
        return list_ai_runs()

    @api.get("/relation/runs")
    def relation_runs(
        source: str = "",
        chapter: str = "",
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        return list_relation_runs(
            limit=max(1, min(limit, 100)), source=source, chapter=chapter
        )

    @api.post("/element/extract/preview")
    def element_extract_preview(request: ElementExtractionRequest) -> dict[str, Any]:
        payload = request.model_dump()
        try:
            result = preview_ai_extraction(**payload)
        except ElementAIError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return preview("element.extract", payload, result)

    @api.post("/element/extract/execute")
    def element_extract_execute(request: ElementExtractionExecute) -> dict[str, str]:
        payload = _payload(request, "preview_token", "accepted", "impact_count")
        confirmed_hash = consume(
            "element.extract",
            payload,
            request.preview_token,
            request.accepted,
            request.impact_count,
        )
        return {
            "job_id": submit_confirmed(
                "element.extract",
                payload,
                lambda: run_ai_extraction(**payload),
                confirmed_hash,
            )
        }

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
        confirmed_hash = consume(
            f"generation.{kind}",
            payload,
            request.preview_token,
            request.accepted,
            request.impact_count,
        )
        job_id = submit_confirmed(
            f"generation.{kind}",
            payload,
            lambda: execute_generation(kind, **payload),
            confirmed_hash,
        )
        return {"job_id": job_id}

    @api.post("/validation/local")
    def validation_local() -> dict[str, Any]:
        return validate_local()

    @api.post("/validation/feishu")
    def validate_feishu(request: Request) -> dict[str, Any]:
        actor = request.state.actor
        require_feishu_capability(actor["actor_role"])
        try:
            return validate_feishu_review_base()
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @api.get("/system/configuration")
    def get_system_configuration() -> dict[str, Any]:
        return system_configuration()

    @api.get("/capabilities")
    def get_capabilities(request: Request) -> dict[str, Any]:
        actor = request.state.actor
        return runtime_capabilities(actor["actor_role"])

    @api.post("/system/configuration/preview")
    def system_configuration_preview(
        request_body: InstanceConfigRequest,
        request: Request,
    ) -> dict[str, Any]:
        require_loopback(request)
        payload = request_body.model_dump()
        try:
            result = preview_instance_config(**payload)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return preview("system.configuration", payload, result)

    @api.post("/system/configuration/execute")
    def system_configuration_execute(
        request_body: InstanceConfigExecute,
        request: Request,
    ) -> dict[str, str]:
        require_loopback(request)
        payload = _payload(
            request_body,
            "preview_token",
            "accepted",
            "impact_count",
        )
        confirmed_hash = consume(
            "system.configuration",
            payload,
            request_body.preview_token,
            request_body.accepted,
            request_body.impact_count,
        )
        return {
            "job_id": submit_confirmed(
                "system.configuration",
                payload,
                lambda: save_instance_config(**payload),
                confirmed_hash,
            )
        }

    @api.post("/system/database-configuration/preview")
    def database_configuration_preview(
        request_body: DatabaseConfigRequest,
        request: Request,
    ) -> dict[str, Any]:
        require_loopback(request)
        payload = request_body.model_dump()
        try:
            result = preview_database_config(**payload)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return preview("system.database-configuration", payload, result)

    @api.post("/system/database-configuration/execute")
    def database_configuration_execute(
        request_body: DatabaseConfigExecute,
        request: Request,
    ) -> dict[str, str]:
        require_loopback(request)
        payload = _payload(
            request_body,
            "preview_token",
            "accepted",
            "impact_count",
        )
        confirmed_hash = consume(
            "system.database-configuration",
            payload,
            request_body.preview_token,
            request_body.accepted,
            request_body.impact_count,
        )
        return {
            "job_id": submit_confirmed(
                "system.database-configuration",
                payload,
                lambda: save_database_config(**payload),
                confirmed_hash,
            )
        }

    @api.post("/system/feishu-wizard/preview")
    def feishu_wizard_preview(
        request_body: FeishuWizardRequest, request: Request
    ) -> dict[str, Any]:
        require_loopback(request)
        payload = request_body.model_dump()
        try:
            result = discover_review_base(**payload)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return preview("system.feishu-wizard", payload, result)

    @api.post("/system/feishu-wizard/execute")
    def feishu_wizard_execute(
        request_body: FeishuWizardExecute, request: Request
    ) -> dict[str, str]:
        require_loopback(request)
        payload = _payload(request_body, "preview_token", "accepted", "impact_count")
        confirmed_hash = consume(
            "system.feishu-wizard",
            payload,
            request_body.preview_token,
            request_body.accepted,
            request_body.impact_count,
        )
        return {
            "job_id": submit_confirmed(
                "system.feishu-wizard",
                payload,
                lambda: configure_review_base(**payload),
                confirmed_hash,
            )
        }

    @api.post("/system/backup/preview")
    def database_backup_preview(
        request_body: DatabaseBackupRequest, request: Request
    ) -> dict[str, Any]:
        require_loopback(request)
        payload = request_body.model_dump()
        try:
            result = preview_backup(**payload)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return preview("system.backup", payload, result)

    @api.post("/system/backup/execute")
    def database_backup_execute(
        request_body: DatabaseBackupExecute, request: Request
    ) -> dict[str, str]:
        require_loopback(request)
        payload = _payload(request_body, "preview_token", "accepted", "impact_count")
        confirmed_hash = consume(
            "system.backup", payload, request_body.preview_token,
            request_body.accepted, request_body.impact_count,
        )
        return {"job_id": submit_confirmed(
            "system.backup", payload, lambda: create_backup(**payload), confirmed_hash
        )}

    @api.post("/system/restore/preview")
    def database_restore_preview(
        request_body: DatabaseRestoreRequest, request: Request
    ) -> dict[str, Any]:
        require_loopback(request)
        payload = request_body.model_dump()
        try:
            result = preview_restore(**payload)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return preview("system.restore", payload, result)

    @api.post("/system/restore/execute")
    def database_restore_execute(
        request_body: DatabaseRestoreExecute, request: Request
    ) -> dict[str, str]:
        require_loopback(request)
        payload = _payload(request_body, "preview_token", "accepted", "impact_count")
        confirmed_hash = consume(
            "system.restore", payload, request_body.preview_token,
            request_body.accepted, request_body.impact_count,
        )
        return {"job_id": submit_confirmed(
            "system.restore", payload, lambda: restore_to_copy(**payload), confirmed_hash
        )}

    @api.post("/system/support-bundle/preview")
    def support_bundle_preview(
        request_body: SupportBundleRequest, request: Request
    ) -> dict[str, Any]:
        require_loopback(request)
        payload = request_body.model_dump()
        try:
            result = preview_support_bundle(**payload)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return preview("system.support-bundle", payload, result)

    @api.post("/system/support-bundle/execute")
    def support_bundle_execute(
        request_body: SupportBundleExecute, request: Request
    ) -> dict[str, str]:
        require_loopback(request)
        payload = _payload(request_body, "preview_token", "accepted", "impact_count")
        confirmed_hash = consume(
            "system.support-bundle", payload, request_body.preview_token,
            request_body.accepted, request_body.impact_count,
        )
        return {"job_id": submit_confirmed(
            "system.support-bundle", payload,
            lambda: create_support_bundle(**payload), confirmed_hash,
        )}

    @api.get("/review-revisions")
    def review_revisions() -> list[dict[str, Any]]:
        return list_revision_queues()

    @api.post("/review-revisions/{queue_id}/{action}-preview")
    def review_revision_preview(
        queue_id: str, action: str, request: RevisionRequest
    ) -> dict[str, Any]:
        if action not in {"revise", "resubmit"}:
            raise HTTPException(status_code=404, detail="未知修订操作")
        payload = {
            "queue_id": queue_id,
            "note": request.note,
            "field_updates": request.field_updates,
            "body": request.body,
        }
        result = (
            preview_revision(
                queue_id,
                request.note,
                request.field_updates,
                request.body,
            )
            if action == "revise"
            else preview_resubmit(queue_id)
        )
        return preview(f"revision.{action}", payload, result)

    @api.post("/review-revisions/{queue_id}/{action}")
    def review_revision_execute(
        queue_id: str, action: str, request: RevisionExecute
    ) -> dict[str, str]:
        if action not in {"revise", "resubmit"}:
            raise HTTPException(status_code=404, detail="未知修订操作")
        payload = {
            "queue_id": queue_id,
            "note": request.note,
            "field_updates": request.field_updates,
            "body": request.body,
        }
        confirmed_hash = consume(
            f"revision.{action}",
            payload,
            request.preview_token,
            request.accepted,
            request.impact_count,
        )
        function = (
            (
                lambda: execute_revision(
                    queue_id,
                    request.note,
                    request.field_updates,
                    request.body,
                )
            )
            if action == "revise"
            else (lambda: execute_resubmit(queue_id))
        )
        return {
            "job_id": submit_confirmed(
                f"revision.{action}", payload, function, confirmed_hash
            )
        }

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
        confirmed_hash = consume(
            "evidence.scope",
            payload,
            request.preview_token,
            request.accepted,
            request.impact_count,
        )
        job_id = submit_confirmed(
            "evidence.scope",
            payload,
            lambda: execute_evidence_scope(payload["definition"]),
            confirmed_hash,
        )
        return {"job_id": job_id}

    @api.post("/evidence/{action}/preview")
    def evidence_action_preview(
        action: str, request: EvidenceActionRequest
    ) -> dict[str, Any]:
        payload = request.model_dump()
        try:
            result = preview_evidence_action(action, payload)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return preview(f"evidence.{action}", payload, result)

    @api.post("/evidence/{action}/execute")
    def evidence_action_execute(
        action: str, request: EvidenceActionExecute
    ) -> dict[str, str]:
        payload = _payload(request, "preview_token", "accepted", "impact_count")
        confirmed_hash = consume(
            f"evidence.{action}",
            payload,
            request.preview_token,
            request.accepted,
            request.impact_count,
        )
        job_id = submit_confirmed(
            f"evidence.{action}",
            payload,
            lambda: execute_evidence_action(action, payload),
            confirmed_hash,
        )
        return {"job_id": job_id}

    @api.get("/review-plans")
    def review_plans(source: str = "", chapter: str = "") -> list[dict[str, Any]]:
        return list_review_plans(source, chapter)

    @api.get("/entities/governance")
    def entities_governance(
        source: str = "",
        chapter: str = "",
        query: str = "",
        entity_type: str = "",
        limit: int = 500,
    ) -> dict[str, Any]:
        return entity_governance(source, chapter, query, entity_type, limit)

    @api.post("/entities/merge-plan/preview")
    def entity_merge_plan_preview(request: EntityMergePlanRequest) -> dict[str, Any]:
        payload = request.model_dump()
        try:
            result = preview_entity_merge_plan(**payload)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return preview("entity.merge-plan", payload, result)

    @api.post("/entities/merge-plan/execute")
    def entity_merge_plan_execute(request: EntityMergePlanExecute) -> dict[str, str]:
        payload = _payload(request, "preview_token", "accepted", "impact_count")
        confirmed_hash = consume(
            "entity.merge-plan",
            payload,
            request.preview_token,
            request.accepted,
            request.impact_count,
        )
        return {
            "job_id": submit_confirmed(
                "entity.merge-plan",
                payload,
                lambda: execute_entity_merge_plan(**payload),
                confirmed_hash,
            )
        }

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
        confirmed_hash = consume(
            "review.plan",
            payload,
            request.preview_token,
            request.accepted,
            request.impact_count,
        )

        def run() -> dict[str, Any]:
            plan = execute_review_plan(payload)
            return {
                "plan_id": plan["plan_id"],
                "object_count": plan["object_count"],
                "batch_count": len(plan["batches"]),
            }

        return {"job_id": submit_confirmed("review.plan", payload, run, confirmed_hash)}

    @api.post("/review-plans/{plan_id}/{action}-preview")
    def review_plan_action_preview(
        plan_id: str,
        action: str,
        request: ReviewActionRequest,
    ) -> dict[str, Any]:
        if action in {"dispatch", "refresh", "finalize"}:
            require_feishu_capability()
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
        if action in {"dispatch", "refresh", "finalize"}:
            require_feishu_capability()
        action_payload = _payload(request, "preview_token", "accepted", "impact_count")
        payload = {"plan_id": plan_id, "action": action, **action_payload}
        confirmed_hash = consume(
            f"review.{action}",
            payload,
            request.preview_token,
            request.accepted,
            request.impact_count,
        )
        job_id = submit_confirmed(
            f"review.{action}",
            payload,
            lambda: execute_review_action(
                plan_id,
                action,
                request.batches,
                request.reviewer_id,
            ),
            confirmed_hash,
        )
        return {"job_id": job_id}

    @api.get("/history")
    def history(limit: int = 100) -> list[dict[str, Any]]:
        return list_history(min(max(limit, 1), 500))

    @api.get("/audit-snapshots")
    def audit_snapshots(limit: int = 100) -> list[dict[str, Any]]:
        return list_audit_snapshots(min(max(limit, 1), 500))

    @api.post("/maintenance/{action}/preview")
    def maintenance_action_preview(
        action: str, request: MaintenanceRequest
    ) -> dict[str, Any]:
        payload = request.model_dump()
        try:
            result = maintenance_preview(action, payload)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return preview(f"maintenance.{action}", payload, result)

    @api.post("/maintenance/{action}/execute")
    def maintenance_action_execute(
        action: str, request: MaintenanceExecute
    ) -> dict[str, str]:
        payload = _payload(request, "preview_token", "accepted", "impact_count")
        confirmed_hash = consume(
            f"maintenance.{action}",
            payload,
            request.preview_token,
            request.accepted,
            request.impact_count,
        )
        return {
            "job_id": submit_confirmed(
                f"maintenance.{action}",
                payload,
                lambda: execute_maintenance(action, payload),
                confirmed_hash,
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
            raise HTTPException(
                status_code=503, detail="UI 尚未构建，请运行 npm run build"
            )
        return FileResponse(index_path)

    @app.get("/submit")
    def submission_portal() -> FileResponse:
        index_path = UI_DIST / "index.html"
        if not index_path.exists():
            raise HTTPException(
                status_code=503, detail="UI 尚未构建，请运行 npm run build"
            )
        return FileResponse(index_path)

    return app
