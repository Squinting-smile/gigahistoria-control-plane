"""Structured application services shared by the local UI routes."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any, Callable

from assessment_workflow import generate_assessments
from bootstrap_workflow import bootstrap_sources
from evidence_workflow import (
    build_snapshot,
    create_scope,
    generate_candidates,
    migrate_snapshot_hash_policy,
    prepare_scope_corpus,
)
from generate_semantic_assets import generate as generate_semantic
from generate_traceability import generate as generate_traceability
from package_workflow import generate_package
from review_workflow import (
    apply_review_decisions,
    archive_review_plan,
    cancel_review_plan,
    compact_review_queue,
    create_review_plan,
    dispatch_review_plan,
    publish_objects,
    read_plan,
    refresh_reviews,
    rollback_review_event,
)
from settings import (
    CONTROL_ROOT,
    DATA_TABLES,
    PIPELINE_STAGES,
    SOURCE_PROFILES,
    VAULT_ROOT,
    normalize_title_key,
)
from sync_feishu import LarkClient, source_context
from validate_assets import local_check
from vault_io import iter_notes, link_target, read_note, sha256_file, sha256_text


def _source_rows() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for path in iter_notes(VAULT_ROOT / "01_source"):
        fields, _ = read_note(path)
        if fields.get("type") != "source":
            continue
        title = str(fields.get("title") or path.stem)
        profile = SOURCE_PROFILES.get(title, {})
        rows.append(
            {
                "source_id": str(fields.get("source_id") or path.stem),
                "source_stem": path.stem,
                "title": title,
                "author": str(fields.get("author", "")),
                "classification": str(fields.get("source_classification", "")),
                "source_key": str(profile.get("subdir", "")),
                "chapter_count": int(fields.get("chapter_count") or 0),
            }
        )
    return rows


def list_sources() -> list[dict[str, Any]]:
    chapter_counts: Counter[str] = Counter()
    corpus_counts: Counter[str] = Counter()
    for path in iter_notes(VAULT_ROOT / "03_chapter"):
        fields, _ = read_note(path)
        chapter_counts[link_target(fields.get("source_id"))] += 1
    for path in iter_notes(VAULT_ROOT / "05_corpus_segment"):
        fields, _ = read_note(path)
        corpus_counts[link_target(fields.get("source_id"))] += 1
    rows = _source_rows()
    for row in rows:
        keys = {row["source_id"], row["source_stem"], row["title"]}
        row["local_chapters"] = sum(chapter_counts[key] for key in keys)
        row["corpus_segments"] = sum(corpus_counts[key] for key in keys)
    return rows


def list_chapters(source: str) -> list[dict[str, Any]]:
    source_row = next(
        (
            row
            for row in _source_rows()
            if source in {row["source_id"], row["source_stem"], row["title"], row["source_key"]}
        ),
        None,
    )
    if not source_row:
        return []
    accepted = {source_row["source_id"], source_row["source_stem"], source_row["title"]}
    rows: list[dict[str, Any]] = []
    for path in iter_notes(VAULT_ROOT / "03_chapter"):
        fields, _ = read_note(path)
        if fields.get("type") != "chapter":
            continue
        if link_target(fields.get("source_id")) not in accepted:
            continue
        chapter_id = str(fields.get("chapter_id") or path.stem)
        corpus_count = sum(
            1
            for corpus_path in iter_notes(VAULT_ROOT / "05_corpus_segment")
            if link_target(read_note(corpus_path)[0].get("chapter_id")) == chapter_id
        )
        rows.append(
            {
                "chapter_id": chapter_id,
                "title": str(fields.get("chapter_title") or path.stem),
                "number": fields.get("chapter_number", ""),
                "review_status": str(fields.get("review_status", "")),
                "corpus_segments": corpus_count,
            }
        )
    return sorted(rows, key=lambda row: (str(row["number"]), row["title"]))


def _scope_matches(path: Path, fields: dict[str, Any], source: str, chapter: str) -> bool:
    source_id, source_name, chapter_id, chapter_title, _ = source_context(path, fields)
    if source and source not in {source_id, source_name}:
        parts = set(path.relative_to(VAULT_ROOT).parts)
        profile = SOURCE_PROFILES.get(source, {})
        if str(profile.get("subdir", "")) not in parts:
            return False
    if chapter and (
        chapter != chapter_id
        and normalize_title_key(chapter) != normalize_title_key(chapter_title)
        and chapter not in path.parts
    ):
        return False
    return True


def object_counts(source: str = "", chapter: str = "") -> dict[str, int]:
    counts: Counter[str] = Counter()
    scoped_entity_links: set[str] = set()
    for key, spec in DATA_TABLES.items():
        if spec.record_type == "entity":
            continue
        for path in iter_notes(VAULT_ROOT / spec.directory):
            fields, _ = read_note(path)
            if fields.get("type") != spec.record_type:
                continue
            if not _scope_matches(path, fields, source, chapter):
                continue
            counts[spec.record_type] += 1
            if spec.record_type == "element":
                entity_link = link_target(fields.get("entity_id"))
                if entity_link:
                    scoped_entity_links.add(entity_link)
            if spec.record_type == "relation":
                scoped_entity_links.update(
                    value
                    for value in (
                        link_target(fields.get("from_entity_id")),
                        link_target(fields.get("to_entity_id")),
                    )
                    if value
                )
    if source or chapter:
        counts["entity"] = len(scoped_entity_links)
    else:
        counts["entity"] = sum(1 for _ in iter_notes(VAULT_ROOT / "07_entity"))
    return dict(counts)


def list_review_plans(source: str = "", chapter: str = "") -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for path in sorted(
        (CONTROL_ROOT / "review_plans").glob("*.json"),
        key=lambda item: item.stat().st_mtime,
        reverse=True,
    ):
        try:
            plan = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        selection = plan.get("selection", {})
        if source and selection.get("source") not in {"", source}:
            continue
        selected_chapter = str(selection.get("chapter", ""))
        if chapter and selected_chapter and normalize_title_key(selected_chapter) != normalize_title_key(chapter):
            continue
        batches = plan.get("batches", [])
        rows.append(
            {
                "plan_id": plan.get("plan_id", path.stem),
                "stage": selection.get("stage", ""),
                "object_type": selection.get("object_type", ""),
                "state": plan.get("state", ""),
                "source": selection.get("source", ""),
                "chapter": selection.get("chapter", ""),
                "object_count": plan.get("object_count", 0),
                "batch_count": len(batches),
                "completed_batches": sum(
                    batch.get("state") in {"review_completed", "applied", "archived"}
                    for batch in batches
                ),
                "created_at": plan.get("created_at", ""),
                "updated_at": plan.get("updated_at", ""),
            }
        )
    return rows


def stage_summary(source: str = "", chapter: str = "") -> list[dict[str, Any]]:
    plans = list_review_plans(source, chapter)
    counts = object_counts(source, chapter)
    result = []
    for stage, (object_type, layer) in PIPELINE_STAGES.items():
        latest = next((plan for plan in plans if plan["stage"] == stage), None)
        count = counts.get(object_type, 0)
        state = latest["state"] if latest else ("ready" if count else "not_started")
        result.append(
            {
                "stage": stage,
                "object_type": object_type,
                "layer": layer,
                "object_count": count,
                "state": state,
                "plan_id": latest["plan_id"] if latest else "",
                "batch_count": latest["batch_count"] if latest else 0,
                "completed_batches": latest["completed_batches"] if latest else 0,
            }
        )
    return result


def dashboard(source: str = "", chapter: str = "") -> dict[str, Any]:
    return {
        "scope": {"source": source, "chapter": chapter},
        "counts": object_counts(source, chapter),
        "stages": stage_summary(source, chapter),
        "plans": list_review_plans(source, chapter)[:8],
        "evidence_scopes": list_evidence_scopes()[:8],
    }


def vault_fingerprint() -> str:
    rows: list[str] = []
    roots = [VAULT_ROOT / key for key in DATA_TABLES]
    roots.extend([VAULT_ROOT / "raw", CONTROL_ROOT / "evidence_scopes", CONTROL_ROOT / "evidence_snapshots"])
    for root in roots:
        if not root.exists():
            continue
        for path in sorted(item for item in root.rglob("*") if item.is_file()):
            if path.suffix.lower() not in {".md", ".txt", ".json"}:
                continue
            rows.append(path.relative_to(VAULT_ROOT).as_posix() + ":" + sha256_file(path))
    return sha256_text("\n".join(rows))


def preview_generation(kind: str, source: str, chapter: str, limit: int | None) -> dict[str, Any]:
    if kind == "bootstrap":
        counts = bootstrap_sources(True)
    elif kind == "traceability":
        counts = generate_traceability(True, source or None, chapter or None)
    elif kind == "semantic":
        counts = generate_semantic(True, limit, source or None, chapter or None)
    else:
        raise ValueError(f"未知生成类型: {kind}")
    return {"kind": kind, "scope": {"source": source, "chapter": chapter}, "counts": counts}


def execute_generation(kind: str, source: str, chapter: str, limit: int | None) -> dict[str, Any]:
    if kind == "bootstrap":
        return bootstrap_sources(False)
    if kind == "traceability":
        return generate_traceability(False, source or None, chapter or None)
    if kind == "semantic":
        return generate_semantic(False, limit, source or None, chapter or None)
    raise ValueError(f"未知生成类型: {kind}")


def validate_local() -> dict[str, Any]:
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        exit_code = local_check(None, None, None, None, False)
    return {"valid": exit_code == 0, "exit_code": exit_code, "output": output.getvalue()}


def preview_review_plan(payload: dict[str, Any]) -> dict[str, Any]:
    plan = create_review_plan(
        payload["stage"],
        payload.get("source") or None,
        payload.get("chapter") or None,
        int(payload.get("batch_size", 500)),
        payload.get("statuses") or None,
        payload.get("limit"),
        payload.get("dependencies") or (),
        persist=False,
    )
    return {
        "stage": plan["selection"]["stage"],
        "object_count": plan["object_count"],
        "batch_count": len(plan["batches"]),
        "batches": [
            {
                "index": batch["index"],
                "batch_id": batch["batch_id"],
                "chapter_id": batch["chapter_id"],
                "object_count": len(batch["objects"]),
                "depends_on": batch["depends_on_batch_id"],
            }
            for batch in plan["batches"]
        ],
    }


def execute_review_plan(payload: dict[str, Any]) -> dict[str, Any]:
    return create_review_plan(
        payload["stage"],
        payload.get("source") or None,
        payload.get("chapter") or None,
        int(payload.get("batch_size", 500)),
        payload.get("statuses") or None,
        payload.get("limit"),
        payload.get("dependencies") or (),
    )


def review_action_preview(
    plan_id: str,
    action: str,
    batches: str = "",
    reviewer_id: str = "",
) -> dict[str, Any]:
    if (
        reviewer_id
        and action in {"dispatch", "refresh", "apply", "finalize"}
        and not reviewer_id.startswith("ou_")
    ):
        raise ValueError("reviewer_id must be a Feishu open_id beginning with 'ou_'")
    plan = read_plan(plan_id)
    if action in {"cancel", "archive"}:
        batches = ""
    selected = [
        batch
        for batch in plan["batches"]
        if not batches or _batch_selected(int(batch["index"]), batches)
    ]
    allowed_states = {
        "dispatch": {
            "planned", "partial", "blocked_dependency", "blocked_data_sync",
            "blocked_stage_gate", "blocked_snapshot",
        },
        "refresh": {"dispatched", "reviewing", "review_completed", "partial"},
        "finalize": {"dispatched", "reviewing", "review_completed", "partial"},
        "apply": {"review_completed"},
        "cancel": {
            "planned", "partial", "blocked_dependency", "blocked_data_sync",
            "blocked_stage_gate", "blocked_snapshot", "stale", "dispatched",
            "reviewing", "review_completed",
        },
        "archive": {"applied", "cancelled", "review_completed"},
    }
    if action not in allowed_states:
        raise ValueError(f"Unknown review action: {action}")
    eligible = [batch for batch in selected if str(batch.get("state")) in allowed_states[action]]
    if not eligible:
        states = sorted({str(batch.get("state") or "unknown") for batch in selected})
        raise ValueError(
            f"Action {action} is not allowed for the selected batch state(s): {', '.join(states)}"
        )
    selected = eligible
    result: dict[str, Any] = {
        "plan_id": plan_id,
        "action": action,
        "batch_count": len(selected),
        "object_count": sum(len(batch.get("objects", [])) for batch in selected),
        "batch_indexes": [batch["index"] for batch in selected],
    }
    if action == "dispatch":
        result["precheck"] = dispatch_review_plan(None, plan_id, batches or None, True)
    elif action == "apply":
        decisions: Counter[str] = Counter()
        for batch in selected:
            root = VAULT_ROOT / "13_review" / "review_queue" / plan["selection"]["stage"] / batch["batch_id"]
            for path in iter_notes(root):
                fields, _ = read_note(path)
                decisions[str(fields.get("human_decision") or "incomplete")] += 1
        result["decisions"] = dict(decisions)
    return result


def _batch_selected(index: int, selector: str) -> bool:
    for token in selector.split(","):
        token = token.strip()
        if not token:
            continue
        if "-" in token:
            start, end = (int(value) for value in token.split("-", 1))
            if min(start, end) <= index <= max(start, end):
                return True
        elif int(token) == index:
            return True
    return False


def execute_review_action(
    plan_id: str,
    action: str,
    batches: str,
    reviewer_id: str,
) -> dict[str, Any]:
    review_action_preview(plan_id, action, batches, reviewer_id)
    if action == "dispatch":
        return dispatch_review_plan(LarkClient(), plan_id, batches or None, False, reviewer_id or None)
    if action == "refresh":
        return refresh_reviews(LarkClient(), plan_id, batches or None, False, reviewer_id or None)
    if action == "apply":
        return apply_review_decisions(LarkClient(), plan_id, batches or None, reviewer_id or None)
    if action == "finalize":
        return refresh_reviews(LarkClient(), plan_id, batches or None, True, reviewer_id or None)
    if action == "archive":
        return archive_review_plan(plan_id)
    if action == "cancel":
        return cancel_review_plan(LarkClient(), plan_id, False, True)
    raise ValueError(f"未知审核操作: {action}")


def list_evidence_scopes() -> list[dict[str, Any]]:
    snapshots_by_scope: Counter[str] = Counter()
    latest_by_scope: dict[str, dict[str, Any]] = {}
    snapshot_root = CONTROL_ROOT / "evidence_snapshots"
    if snapshot_root.exists():
        for path in sorted(snapshot_root.glob("*.json")):
            try:
                snapshot = json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                continue
            scope_id = str(snapshot.get("scope_id", ""))
            snapshots_by_scope[scope_id] += 1
            latest_by_scope[scope_id] = snapshot
    rows = []
    scope_root = CONTROL_ROOT / "evidence_scopes"
    if scope_root.exists():
        for path in sorted(scope_root.glob("*.json"), key=lambda item: item.stat().st_mtime, reverse=True):
            try:
                scope = json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                continue
            scope_id = str(scope.get("scope_id", path.stem))
            latest = latest_by_scope.get(scope_id, {})
            rows.append(
                {
                    **scope,
                    "snapshot_count": snapshots_by_scope[scope_id],
                    "latest_snapshot_id": latest.get("snapshot_id", ""),
                    "latest_complete": bool(latest.get("complete"))
                    and int(latest.get("corpus_split_policy_version") or 0) >= 2,
                    "latest_policy_current": int(
                        latest.get("corpus_split_policy_version") or 0
                    ) >= 2,
                }
            )
    return rows


def _with_definition_file(definition: dict[str, Any], function: Callable[[Path], dict[str, Any]]) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as temp_dir:
        path = Path(temp_dir) / "scope.json"
        path.write_text(json.dumps(definition, ensure_ascii=False), encoding="utf-8")
        return function(path)


def preview_evidence_scope(definition: dict[str, Any]) -> dict[str, Any]:
    return _with_definition_file(definition, lambda path: create_scope(path, True))


def execute_evidence_scope(definition: dict[str, Any]) -> dict[str, Any]:
    return _with_definition_file(definition, lambda path: create_scope(path, False))


def preview_evidence_action(action: str, payload: dict[str, Any]) -> dict[str, Any]:
    if action == "corpus-prepare":
        result = prepare_scope_corpus(payload["scope_id"], True, False)
        result["can_execute"] = not result.get("protected_records") and not result.get(
            "blocking_snapshots"
        )
        return result
    if action == "index":
        return build_snapshot(
            payload["scope_id"],
            bool(payload.get("incremental")),
            bool(payload.get("allow_partial")),
            True,
        )
    if action == "candidates":
        return generate_candidates(
            payload["snapshot_id"],
            float(payload.get("threshold", 0.18)),
            int(payload.get("top_k", 5)),
            True,
        )
    if action == "assessment":
        return generate_assessments(payload["snapshot_id"], True)
    if action == "package":
        return generate_package(payload["snapshot_id"], True)
    if action == "hash-migrate":
        return migrate_snapshot_hash_policy(payload["snapshot_id"], True, False)
    raise ValueError(f"未知 Evidence 操作: {action}")


def execute_evidence_action(action: str, payload: dict[str, Any]) -> dict[str, Any]:
    if action == "corpus-prepare":
        return prepare_scope_corpus(payload["scope_id"], False, True)
    if action == "index":
        return build_snapshot(
            payload["scope_id"],
            bool(payload.get("incremental")),
            bool(payload.get("allow_partial")),
            False,
        )
    if action == "candidates":
        return generate_candidates(
            payload["snapshot_id"],
            float(payload.get("threshold", 0.18)),
            int(payload.get("top_k", 5)),
            False,
        )
    if action == "assessment":
        return generate_assessments(payload["snapshot_id"], False)
    if action == "package":
        return generate_package(payload["snapshot_id"], False)
    if action == "hash-migrate":
        return migrate_snapshot_hash_policy(payload["snapshot_id"], False, True)
    raise ValueError(f"未知 Evidence 操作: {action}")


def list_history(limit: int = 100) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    root = CONTROL_ROOT / "review_history"
    if not root.exists():
        return events
    for path in root.rglob("*.ndjson"):
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            event["history_path"] = path.relative_to(VAULT_ROOT).as_posix()
            event["event_id"] = str(
                event.get("event_id") or event.get("review_event_id") or ""
            )
            event["reviewer_id"] = str(
                event.get("reviewer_id") or event.get("reviewer") or ""
            )
            events.append(event)
    return sorted(
        events,
        key=lambda row: str(row.get("applied_at") or row.get("reviewed_at") or ""),
        reverse=True,
    )[:limit]


def maintenance_preview(action: str, payload: dict[str, Any]) -> dict[str, Any]:
    if action == "publish":
        return publish_objects(payload.get("source"), payload.get("chapter"), True)
    if action == "rollback":
        return rollback_review_event(payload["event_id"], True)
    if action == "compact":
        return compact_review_queue(
            LarkClient(),
            int(payload.get("keep_completed_batches", 1)),
            True,
            False,
            int(payload.get("completed_retention_days", 30)),
            int(payload.get("model_run_retention_days", 90)),
        )
    raise ValueError(f"未知维护操作: {action}")


def execute_maintenance(action: str, payload: dict[str, Any]) -> dict[str, Any]:
    if action == "publish":
        return publish_objects(payload.get("source"), payload.get("chapter"), False, True)
    if action == "rollback":
        return rollback_review_event(payload["event_id"], False, True)
    if action == "compact":
        return compact_review_queue(
            LarkClient(),
            int(payload.get("keep_completed_batches", 1)),
            False,
            True,
            int(payload.get("completed_retention_days", 30)),
            int(payload.get("model_run_retention_days", 90)),
        )
    raise ValueError(f"未知维护操作: {action}")
