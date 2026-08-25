"""Local ReviewPlan orchestration and controlled Feishu review writeback."""

from __future__ import annotations

import json
import os
import re
import time
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

from directory_layout import (
    ensure_layout,
    model_run_path,
    review_batch_path,
    review_plan_path,
    review_queue_path,
)
from settings import (
    CONTROL_ROOT,
    EXPECTED_SELECT_OPTIONS,
    PIPELINE_STAGES,
    REVIEW_TABLES,
    STAGE_DEFAULT_STATUSES,
    STAGE_DEPENDENCIES,
    TableSpec,
    TYPE_TO_SPEC,
    VAULT_ROOT,
    normalize_title_key,
)
from sync_feishu import (
    LarkError,
    REVIEW_HASH_IGNORED,
    VaultIndex,
    convert_value,
    extract_batch_ids,
    extract_record_id,
    review_record,
    source_context,
    unwrap_cell,
)
from review_platform import ReviewPlatformClient
from vault_io import (
    atomic_write_json,
    content_hash,
    iter_notes,
    link_target,
    note_link,
    read_note,
    replace_with_retry,
    restore_snapshot,
    sha256_text,
    snapshot_files,
    write_note,
)


FINAL_DECISIONS = {"approved", "rejected"}
ALL_DECISIONS = FINAL_DECISIONS | {"needs_revision"}
PLAN_VERSION = "1"
OBJECT_TOKENS = {
    "chapter": "CHA",
    "segment": "SEG",
    "element": "ELE",
    "corpus_segment": "COR",
    "entity": "ENT",
    "relation": "REL",
    "evidence": "EVI",
    "confidence_assessment": "CON",
    "term": "TER",
    "package_manifest": "PKG",
}


class ReviewWorkflowError(RuntimeError):
    pass


def now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _bump_content_version(fields: dict[str, Any]) -> None:
    try:
        fields["content_version"] = str(int(fields.get("content_version", "1")) + 1)
    except (TypeError, ValueError):
        fields["content_version"] = "2"


def _user_open_id(value: object) -> str:
    if isinstance(value, list):
        for item in value:
            resolved = _user_open_id(item)
            if resolved:
                return resolved
        return ""
    if isinstance(value, dict):
        for key in ("id", "open_id", "user_id"):
            candidate = str(value.get(key) or "")
            if candidate:
                return candidate
    candidate = str(value or "")
    return candidate if candidate.startswith("ou_") else ""


def _parse_timestamp(value: object) -> datetime | None:
    value = unwrap_cell(value)
    if isinstance(value, (int, float)):
        timestamp = float(value)
        if timestamp > 10_000_000_000:
            timestamp /= 1000
        return datetime.fromtimestamp(timestamp)
    text = str(value or "").strip()
    if text.isdigit():
        timestamp = float(text)
        if timestamp > 10_000_000_000:
            timestamp /= 1000
        return datetime.fromtimestamp(timestamp)
    for pattern in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, pattern)
        except ValueError:
            continue
    return None


def _stage_statuses(fields: dict[str, Any]) -> dict[str, str]:
    value = fields.get("stage_review_statuses", "")
    if isinstance(value, dict):
        return {str(key): str(status) for key, status in value.items()}
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return {}
        if isinstance(parsed, dict):
            return {str(key): str(status) for key, status in parsed.items()}
    return {}


def _stage_status(fields: dict[str, Any], stage: str) -> str:
    statuses = _stage_statuses(fields)
    if stage == "B5_element_bind":
        return statuses.get(stage, "unreviewed")
    return statuses.get(stage, str(fields.get("review_status", "")))


def _set_stage_status(fields: dict[str, Any], stage: str, status: str) -> None:
    statuses = _stage_statuses(fields)
    statuses[stage] = status
    fields["stage_review_statuses"] = json.dumps(
        statuses,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    if stage != "B5_element_bind":
        fields["review_status"] = status


def _review_hash_ignored(stage: str) -> set[str]:
    ignored = set(REVIEW_HASH_IGNORED)
    if stage == "P1_package_delivery":
        ignored.update({"status", "client_delivery_status"})
    return ignored


def _stage_gate_hash_ignored(stage: str) -> set[str]:
    ignored = _review_hash_ignored(stage)
    if stage == "B4_corpus_segment":
        ignored.update({"active_assessment_id", "final_confidence", "content_version"})
    return ignored


def _safe_state_token(value: str) -> str:
    token = re.sub(r"[^A-Za-z0-9_.-]+", "_", value.strip())
    return token or "GLOBAL"


def stage_gate_path(chapter_id: str, stage: str) -> Path:
    return (
        CONTROL_ROOT
        / "stage_states"
        / _safe_state_token(chapter_id or "GLOBAL")
        / f"{_safe_state_token(stage)}.json"
    )


def read_stage_gate(chapter_id: str, stage: str) -> dict[str, Any] | None:
    path = stage_gate_path(chapter_id, stage)
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def _write_stage_gate(payload: dict[str, Any]) -> Path:
    path = stage_gate_path(
        str(payload.get("chapter_id", "GLOBAL")),
        str(payload["stage"]),
    )
    atomic_write_json(path, payload)
    return path


def _invalidate_stage_gates(
    stage: str,
    chapter_ids: Iterable[str],
    event_id: str,
    dry_run: bool = False,
) -> int:
    stages = list(PIPELINE_STAGES)
    if stage not in stages:
        return 0
    affected_stages = stages[stages.index(stage) :]
    invalidated = 0
    for chapter_id in sorted(set(chapter_ids)):
        for affected_stage in affected_stages:
            gate = read_stage_gate(chapter_id, affected_stage)
            if not gate or gate.get("state") == "invalidated":
                continue
            invalidated += 1
            if dry_run:
                continue
            gate["previous_state"] = gate.get("state", "")
            gate["state"] = "invalidated"
            gate["reason"] = f"invalidated by rollback of {event_id} at {stage}"
            gate["invalidated_by_event_id"] = event_id
            gate["invalidated_at"] = now_text()
            _write_stage_gate(gate)
    return invalidated


def show_stage_gate(
    stage: str,
    chapter_id: str | None = None,
) -> list[dict[str, Any]]:
    if stage not in PIPELINE_STAGES:
        raise ReviewWorkflowError(f"Unknown pipeline stage: {stage}")
    if chapter_id:
        gate = read_stage_gate(chapter_id, stage)
        return [gate] if gate else []
    stage_state_root = CONTROL_ROOT / "stage_states"
    return [
        json.loads(path.read_text(encoding="utf-8"))
        for path in sorted(stage_state_root.glob(f"*/{_safe_state_token(stage)}.json"))
    ]


def _mark_dispatched_object(
    path: Path,
    stage: str,
    review_status: str,
) -> None:
    if not path.exists() or path == VAULT_ROOT:
        return
    fields, body = read_note(path)
    _set_stage_status(fields, stage, review_status)
    if fields.get("type") == "package_manifest":
        fields["status"] = "reviewing"
    write_note(path, fields, body)


def waive_stage(
    stage: str,
    chapter_id: str,
    reason: str,
    source: str = "",
    chapter: str = "",
) -> dict[str, Any]:
    if stage not in PIPELINE_STAGES or stage == "B1_chapter":
        raise ReviewWorkflowError("Only downstream pipeline stages can be waived")
    if not chapter_id.strip() or not reason.strip():
        raise ReviewWorkflowError("Stage waiver requires chapter_id and reason")
    existing_gate = read_stage_gate(chapter_id, stage)
    if existing_gate and existing_gate.get("state") in {
        "completed",
        "not_applicable",
        "applied",
        "archived",
        "published",
    }:
        raise ReviewWorkflowError(
            f"Stage is already complete or waived: {stage} / {chapter_id}"
        )
    payload = {
        "schema": "gigahistoria.stage_gate",
        "schema_version": 1,
        "stage": stage,
        "chapter_id": chapter_id,
        "source": source,
        "chapter": chapter,
        "state": "not_applicable",
        "reason": reason.strip(),
        "plan_id": "",
        "batch_ids": [],
        "objects": [],
        "snapshot_hash": sha256_text(
            f"{stage}|{chapter_id}|not_applicable|{reason.strip()}"
        ),
        "completed_at": now_text(),
    }
    _write_stage_gate(payload)
    return payload


def require_stage_gate(
    stage: str,
    chapter_id: str,
    allowed: set[str] | None = None,
) -> dict[str, Any]:
    gate = validate_stage_gate(chapter_id, stage)
    allowed_states = allowed or {"completed", "not_applicable"}
    if not gate or gate.get("state") not in allowed_states:
        state = gate.get("state", "missing") if gate else "missing"
        raise ReviewWorkflowError(
            f"Stage gate {stage} for {chapter_id} is {state}; "
            f"expected one of {sorted(allowed_states)}"
        )
    return gate


def read_plan(plan_id: str) -> dict[str, Any]:
    path = review_plan_path(plan_id)
    if not path.exists():
        raise ReviewWorkflowError(f"ReviewPlan does not exist: {plan_id}")
    return json.loads(path.read_text(encoding="utf-8"))


def write_plan(plan: dict[str, Any]) -> Path:
    ensure_layout()
    path = review_plan_path(str(plan["plan_id"]))
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(
        json.dumps(plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    replace_with_retry(temp, path)
    return path


def _safe_token(value: str, fallback: str, size: int = 12) -> str:
    ascii_value = re.sub(r"[^A-Za-z0-9]+", "", value).upper()
    if ascii_value:
        return ascii_value[-size:]
    return fallback + sha256_text(value)[:6].upper()


def _chapter_token(chapter_id: str) -> str:
    match = re.search(r"(\d{1,6})$", chapter_id)
    return f"CH{int(match.group(1)):04d}" if match else _safe_token(chapter_id, "CH")


def _batch_selector(value: str | None, maximum: int) -> set[int]:
    if not value:
        return set(range(1, maximum + 1))
    result: set[int] = set()
    for token in value.split(","):
        token = token.strip()
        if not token:
            continue
        if "-" in token:
            start_text, end_text = token.split("-", 1)
            start, end = int(start_text), int(end_text)
            result.update(range(min(start, end), max(start, end) + 1))
        else:
            result.add(int(token))
    invalid = sorted(number for number in result if number < 1 or number > maximum)
    if invalid:
        raise ReviewWorkflowError(f"Batch indexes out of range: {invalid}")
    return result


def _scope(path: Path, fields: dict[str, Any]) -> dict[str, str]:
    try:
        source_id, source_name, chapter_id, chapter_title, _ = source_context(
            path, fields
        )
    except ValueError:
        source_id = link_target(fields.get("source_id"))
        source_name = str(fields.get("source_name") or source_id)
        chapter_id = link_target(fields.get("chapter_id"))
        chapter_title = str(
            fields.get("chapter_title") or fields.get("chapter_name") or chapter_id
        )
    parts = path.relative_to(VAULT_ROOT).parts
    source_key = next((part for part in parts if part.startswith("src_")), "")
    return {
        "source_id": source_id,
        "source_name": source_name,
        "source_key": source_key,
        "chapter_id": chapter_id,
        "chapter_title": chapter_title,
    }


def _matches_scope(
    scope: dict[str, str], source: str | None, chapter: str | None
) -> bool:
    if source:
        source_values = {scope["source_id"], scope["source_name"], scope["source_key"]}
        if source not in source_values:
            return False
    if chapter:
        chapter_values = {scope["chapter_id"], scope["chapter_title"]}
        if chapter not in chapter_values and normalize_title_key(chapter) not in {
            normalize_title_key(value) for value in chapter_values
        }:
            return False
    return True


def review_dependency_index() -> dict[str, Any]:
    rejected_segments: set[str] = set()
    approved_segments: set[str] = set()
    invalid_corpus_from_segment: set[str] = set()
    invalid_corpus: set[str] = set()
    approved_corpus: set[str] = set()
    invalid_elements_b3: set[str] = set()
    invalid_elements_b5: set[str] = set()
    approved_elements_b5: set[str] = set()
    invalid_entities: set[str] = set()
    approved_entities: set[str] = set()
    corpus_chapters: dict[str, str] = {}
    element_chapters: dict[str, str] = {}
    entity_chapters: dict[str, set[str]] = defaultdict(set)
    bound_entity_chapters: dict[str, set[str]] = defaultdict(set)

    def keys(path: Path, fields: dict[str, Any], id_field: str) -> set[str]:
        return {path.stem, str(fields.get(id_field, ""))} - {""}

    for path in iter_notes(VAULT_ROOT / "04_segment"):
        fields, _body = read_note(path)
        if fields.get("type") != "segment":
            continue
        if fields.get("review_status") == "rejected":
            rejected_segments.update(keys(path, fields, "segment_id"))
        elif fields.get("review_status") in {"approved", "published"}:
            approved_segments.update(keys(path, fields, "segment_id"))
    for path in iter_notes(VAULT_ROOT / "05_corpus_segment"):
        fields, _body = read_note(path)
        if fields.get("type") != "corpus_segment":
            continue
        corpus_keys = keys(path, fields, "corpus_segment_id")
        chapter_id = link_target(fields.get("chapter_id"))
        for key in corpus_keys:
            corpus_chapters[key] = chapter_id
        if link_target(fields.get("segment_id")) in rejected_segments:
            invalid_corpus_from_segment.update(corpus_keys)
        if (
            fields.get("review_status") == "rejected"
            or corpus_keys & invalid_corpus_from_segment
        ):
            invalid_corpus.update(corpus_keys)
        elif fields.get("review_status") in {"approved", "published"}:
            approved_corpus.update(corpus_keys)
    for path in iter_notes(VAULT_ROOT / "06_element"):
        fields, _body = read_note(path)
        if fields.get("type") != "element":
            continue
        element_keys = keys(path, fields, "element_id")
        chapter_id = corpus_chapters.get(
            link_target(fields.get("corpus_segment_id")), ""
        )
        for key in element_keys:
            element_chapters[key] = chapter_id
        entity_id = link_target(fields.get("entity_id"))
        if entity_id and chapter_id:
            bound_entity_chapters[entity_id].add(chapter_id)
        if (
            fields.get("review_status") == "rejected"
            or link_target(fields.get("segment_id")) in rejected_segments
        ):
            invalid_elements_b3.update(element_keys)
        if (
            _stage_status(fields, "B5_element_bind") == "rejected"
            or element_keys & invalid_elements_b3
        ):
            invalid_elements_b5.update(element_keys)
        elif fields.get("review_status") in {"approved", "published"} and _stage_status(
            fields, "B5_element_bind"
        ) in {"approved", "published"}:
            approved_elements_b5.update(element_keys)
    for path in iter_notes(VAULT_ROOT / "07_entity"):
        fields, _body = read_note(path)
        if fields.get("type") != "entity":
            continue
        element_ids = {link_target(value) for value in fields.get("element_ids", [])}
        entity_keys = keys(path, fields, "entity_id")
        chapters = {
            element_chapters.get(element_id, "") for element_id in element_ids
        } - {""}
        for key in entity_keys:
            chapters.update(bound_entity_chapters.get(key, set()))
        for key in entity_keys:
            entity_chapters[key].update(chapters)
        if fields.get("review_status") == "rejected" or (
            element_ids and element_ids <= invalid_elements_b5
        ):
            invalid_entities.update(entity_keys)
        elif fields.get("review_status") in {"approved", "published"}:
            approved_entities.update(entity_keys)
    return {
        "rejected_segments": rejected_segments,
        "approved_segments": approved_segments,
        "invalid_corpus_from_segment": invalid_corpus_from_segment,
        "invalid_corpus": invalid_corpus,
        "approved_corpus": approved_corpus,
        "invalid_elements_b3": invalid_elements_b3,
        "invalid_elements_b5": invalid_elements_b5,
        "approved_elements_b5": approved_elements_b5,
        "invalid_entities": invalid_entities,
        "approved_entities": approved_entities,
        "corpus_chapters": corpus_chapters,
        "element_chapters": element_chapters,
        "entity_chapters": dict(entity_chapters),
    }


def _eligible_stage_object(
    stage: str,
    fields: dict[str, Any],
    index: dict[str, Any],
) -> bool:
    corpus_id = link_target(fields.get("corpus_segment_id"))
    if stage == "B3_element_draft":
        segment_id = link_target(fields.get("segment_id"))
        return bool(segment_id) and segment_id in index["approved_segments"]
    if stage == "B4_corpus_segment":
        return link_target(fields.get("segment_id")) not in index["rejected_segments"]
    if stage == "B5_element_bind":
        return (
            fields.get("review_status") != "rejected"
            and bool(corpus_id)
            and corpus_id in index["approved_corpus"]
        )
    if stage == "B6_entity":
        element_ids = {link_target(value) for value in fields.get("element_ids", [])}
        return not element_ids or not element_ids <= index["invalid_elements_b5"]
    if stage == "B7_relation":
        endpoint_ids = {
            link_target(fields.get("from_entity_id")),
            link_target(fields.get("to_entity_id")),
        } - {""}
        source_element_id = link_target(fields.get("source_element_id"))
        source_chapter = index.get("element_chapters", {}).get(source_element_id, "")
        endpoint_chapters = index.get("entity_chapters", {})
        return (
            len(endpoint_ids) == 2
            and endpoint_ids <= index["approved_entities"]
            and bool(source_element_id)
            and source_element_id in index["approved_elements_b5"]
            and bool(source_chapter)
            and all(
                source_chapter in endpoint_chapters.get(endpoint_id, set())
                for endpoint_id in endpoint_ids
            )
            and bool(str(fields.get("action_predicate", "")).strip())
            and fields.get("relation_type")
            in EXPECTED_SELECT_OPTIONS[("relation", "relation_type")]
        )
    if stage in {"B8_evidence", "B9_confidence"}:
        return corpus_id not in index["invalid_corpus"]
    if stage == "B10_term":
        return (
            link_target(fields.get("source_element_id"))
            not in index["invalid_elements_b5"]
        )
    return True


def _local_dependencies(stage: str, chapter_id: str) -> list[str]:
    previous = STAGE_DEPENDENCIES.get(stage)
    if not previous:
        return []
    groups: dict[str, list[tuple[str, str]]] = defaultdict(list)
    root = VAULT_ROOT / "13_review" / "review_batch"
    for path in iter_notes(root):
        fields, _ = read_note(path)
        if fields.get("type") != "review_batch":
            continue
        if fields.get("pipeline_stage") != previous:
            continue
        if str(fields.get("chapter_id", "")) != chapter_id:
            continue
        if fields.get("status") == "cancelled":
            continue
        batch_id = str(fields.get("batch_id", ""))
        if batch_id:
            plan_id = str(fields.get("review_plan_id") or batch_id)
            started_at = str(
                fields.get("started_at")
                or fields.get("completed_at")
                or path.stat().st_mtime_ns
            )
            groups[plan_id].append((started_at, batch_id))
    if not groups:
        return []
    latest_plan = max(
        groups,
        key=lambda plan_id: max(started for started, _batch_id in groups[plan_id]),
    )
    return sorted({batch_id for _started, batch_id in groups[latest_plan]})


def create_review_plan(
    stage: str,
    source: str | None = None,
    chapter: str | None = None,
    batch_size: int = 500,
    statuses: Iterable[str] | None = None,
    limit: int | None = None,
    dependencies: Iterable[str] = (),
    persist: bool = True,
) -> dict[str, Any]:
    if stage not in PIPELINE_STAGES:
        raise ReviewWorkflowError(f"Unknown pipeline stage: {stage}")
    if stage == "B11_cross_chapter_merge":
        raise ReviewWorkflowError(
            "B11 requires explicit merge-candidate payloads and cannot be planned from ordinary Entity notes."
        )
    if not 1 <= batch_size <= 500:
        raise ReviewWorkflowError("ReviewBatch size must be between 1 and 500")

    object_type, data_layer = PIPELINE_STAGES[stage]
    spec = TYPE_TO_SPEC[object_type]
    accepted_statuses = set(
        statuses or STAGE_DEFAULT_STATUSES.get(stage, ("draft_ai", "revised"))
    )
    dependency_index = review_dependency_index()
    selected: list[dict[str, Any]] = []
    for path in iter_notes(VAULT_ROOT / spec.directory):
        fields, body = read_note(path)
        if fields.get("type") != object_type:
            continue
        if not _eligible_stage_object(stage, fields, dependency_index):
            continue
        if accepted_statuses and _stage_status(fields, stage) not in accepted_statuses:
            continue
        scope = _scope(path, fields)
        if not _matches_scope(scope, source, chapter):
            continue
        selected.append(
            {
                "source_path": path.relative_to(VAULT_ROOT).as_posix(),
                "object_id": str(fields.get(spec.id_field) or path.stem),
                "content_hash": content_hash(
                    fields,
                    body,
                    _stage_gate_hash_ignored(stage),
                ),
                "content_version": str(fields.get("content_version", "1")),
                **scope,
            }
        )
        if limit is not None and len(selected) >= limit:
            break
    if not selected:
        raise ReviewWorkflowError("No local objects match the requested review scope")

    if stage == "B8_evidence":
        from evidence_workflow import (
            snapshots_for_evidence,
            validate_evidence_gate,
        )

        evidence_ids = [str(row["object_id"]) for row in selected]
        snapshot_map = snapshots_for_evidence(evidence_ids)
        gate_errors = validate_evidence_gate(evidence_ids, snapshot_map)
        if gate_errors:
            raise ReviewWorkflowError(
                "B8 Evidence gate failed: " + "; ".join(gate_errors[:10])
            )
        for row in selected:
            row["evidence_snapshot_id"] = snapshot_map[str(row["object_id"])]
    if stage == "B9_confidence":
        missing_snapshot = []
        for row in selected:
            fields, body = read_note(VAULT_ROOT / row["source_path"])
            snapshots = re.findall(r"\bECS_[A-Z0-9]+\b", body)
            if not snapshots:
                missing_snapshot.append(
                    str(fields.get("assessment_id", row["object_id"]))
                )
            elif len(set(snapshots)) == 1:
                row["evidence_snapshot_id"] = snapshots[0]
        if missing_snapshot:
            raise ReviewWorkflowError(
                "B9 assessments are missing coverage snapshots: "
                + ", ".join(missing_snapshot[:10])
            )
    if stage == "P1_package_delivery":
        missing_snapshot = []
        for row in selected:
            fields, _body = read_note(VAULT_ROOT / row["source_path"])
            snapshot_id = str(fields.get("evidence_snapshot_id", ""))
            if not snapshot_id:
                missing_snapshot.append(str(row["object_id"]))
            else:
                row["evidence_snapshot_id"] = snapshot_id
        if missing_snapshot:
            raise ReviewWorkflowError(
                "P1 packages are missing evidence snapshots: "
                + ", ".join(missing_snapshot[:10])
            )
    if stage in {"B8_evidence", "B9_confidence", "P1_package_delivery"}:
        from evidence_workflow import validate_snapshot_integrity

        snapshot_ids = {
            str(row.get("evidence_snapshot_id", ""))
            for row in selected
            if row.get("evidence_snapshot_id")
        }
        if len(snapshot_ids) != 1:
            raise ReviewWorkflowError(
                f"{stage} review scope must contain exactly one Evidence snapshot"
            )
        validate_snapshot_integrity(next(iter(snapshot_ids)))

    selected.sort(key=lambda row: row["source_path"])
    created_at = now_text()
    seed = json.dumps(
        {
            "created_at": created_at,
            "stage": stage,
            "source": source,
            "chapter": chapter,
            "count": len(selected),
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    plan_id = (
        f"RP_{datetime.now():%Y%m%d_%H%M%S_%f}_"
        f"{stage.split('_', 1)[0]}_{sha256_text(seed)[:6].upper()}"
    )
    explicit_dependencies = sorted(set(value for value in dependencies if value))
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in selected:
        grouped[row["chapter_id"] or "GLOBAL"].append(row)

    batches: list[dict[str, Any]] = []
    plan_suffix = sha256_text(plan_id)[:4].upper()
    for chapter_id, rows in sorted(grouped.items()):
        scope_token = _chapter_token(chapter_id) if chapter_id != "GLOBAL" else "GLOBAL"
        object_token = OBJECT_TOKENS.get(object_type, "OBJ")
        stage_token = stage.split("_", 1)[0]
        batch_dependencies = explicit_dependencies or _local_dependencies(
            stage, chapter_id
        )
        for start in range(0, len(rows), batch_size):
            sequence = start // batch_size + 1
            batch_id = (
                f"RB_{datetime.now():%Y%m%d}_{scope_token}_{stage_token}_"
                f"{object_token}_{plan_suffix}_{sequence:03d}"
            )
            batches.append(
                {
                    "index": len(batches) + 1,
                    "batch_id": batch_id,
                    "chapter_id": chapter_id,
                    "depends_on_batch_id": batch_dependencies,
                    "state": "planned",
                    "priority": "medium",
                    "objects": rows[start : start + batch_size],
                    "success_count": 0,
                    "fail_count": 0,
                }
            )

    plan = {
        "schema": "gigahistoria.review_plan",
        "schema_version": PLAN_VERSION,
        "plan_id": plan_id,
        "created_at": created_at,
        "updated_at": created_at,
        "state": "planned",
        "selection": {
            "stage": stage,
            "object_type": object_type,
            "data_layer": data_layer,
            "source": source or "",
            "chapter": chapter or "",
            "statuses": sorted(accepted_statuses),
        },
        "batch_size": batch_size,
        "object_count": len(selected),
        "batches": batches,
    }
    if persist:
        write_plan(plan)
    return plan


def create_b11_review_plan(
    candidate_file: Path,
    batch_size: int = 500,
    dependencies: Iterable[str] = (),
) -> dict[str, Any]:
    if not 1 <= batch_size <= 500:
        raise ReviewWorkflowError("ReviewBatch size must be between 1 and 500")
    if not candidate_file.exists():
        raise ReviewWorkflowError(
            f"B11 candidate file does not exist: {candidate_file}"
        )
    raw = json.loads(candidate_file.read_text(encoding="utf-8-sig"))
    candidates = raw.get("candidates", []) if isinstance(raw, dict) else raw
    if not isinstance(candidates, list) or not candidates:
        raise ReviewWorkflowError(
            "B11 candidate file must contain a non-empty candidate list"
        )

    rows: list[dict[str, Any]] = []
    for candidate in candidates:
        if not isinstance(candidate, dict):
            raise ReviewWorkflowError("Every B11 candidate must be a JSON object")
        member_ids = sorted(
            set(str(value) for value in candidate.get("member_entity_ids", []))
        )
        survivor_id = str(candidate.get("proposed_survivor_id", ""))
        if len(member_ids) < 2 or survivor_id not in member_ids:
            raise ReviewWorkflowError(
                "B11 candidate requires at least two member_entity_ids and a survivor among them"
            )
        entity_paths: dict[str, Path] = {}
        entity_types: set[str] = set()
        member_hashes: dict[str, str] = {}
        for entity_id in member_ids:
            path = _find_entity_by_id(entity_id)
            if not path:
                raise ReviewWorkflowError(
                    f"B11 member Entity not found locally: {entity_id}"
                )
            fields, body = read_note(path)
            entity_paths[entity_id] = path
            entity_types.add(str(fields.get("entity_type", "")))
            member_hashes[entity_id] = content_hash(fields, body, REVIEW_HASH_IGNORED)
        if len(entity_types) != 1:
            raise ReviewWorkflowError(
                f"B11 candidate mixes Entity types: {sorted(entity_types)}"
            )

        payload = dict(candidate)
        payload["schema"] = "b11_entity_merge_candidate.v1"
        payload["member_entity_ids"] = member_ids
        payload["proposed_survivor_id"] = survivor_id
        payload["member_entity_paths"] = {
            entity_id: path.relative_to(VAULT_ROOT).as_posix()
            for entity_id, path in entity_paths.items()
        }
        payload["before_hash"] = sha256_text(
            json.dumps(member_hashes, ensure_ascii=False, sort_keys=True)
        )
        candidate_id = str(payload.get("candidate_id", ""))
        if not candidate_id:
            candidate_id = (
                "B11C_"
                + sha256_text(json.dumps(payload, ensure_ascii=False, sort_keys=True))[
                    :16
                ].upper()
            )
            payload["candidate_id"] = candidate_id
        chapter_ids = [
            str(value) for value in payload.get("member_chapter_ids", []) if value
        ]
        anchor_chapter = str(
            payload.get("anchor_chapter_id")
            or (chapter_ids[0] if chapter_ids else "GLOBAL")
        )
        candidate_hash = sha256_text(
            json.dumps(
                payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            )
        )
        rows.append(
            {
                "source_path": "",
                "object_id": candidate_id,
                "content_hash": candidate_hash,
                "content_version": str(payload.get("content_version", "1")),
                "source_id": "",
                "source_name": "",
                "source_key": "",
                "chapter_id": anchor_chapter,
                "chapter_title": str(
                    payload.get("anchor_chapter_title", anchor_chapter)
                ),
                "candidate_payload": payload,
            }
        )

    created_at = now_text()
    seed = candidate_file.resolve().as_posix() + created_at
    plan_id = f"RP_{datetime.now():%Y%m%d_%H%M%S}_B11_{sha256_text(seed)[:6].upper()}"
    explicit_dependencies = sorted(set(value for value in dependencies if value))
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        grouped[row["chapter_id"]].append(row)
    batches: list[dict[str, Any]] = []
    suffix = sha256_text(plan_id)[:4].upper()
    for chapter_id, chapter_rows in sorted(grouped.items()):
        discovered_dependencies: set[str] = set()
        for row in chapter_rows:
            for member_chapter in row["candidate_payload"].get(
                "member_chapter_ids", []
            ):
                discovered_dependencies.update(
                    _local_dependencies("B11_cross_chapter_merge", str(member_chapter))
                )
        batch_dependencies = explicit_dependencies or sorted(discovered_dependencies)
        if not batch_dependencies:
            raise ReviewWorkflowError(
                "B11 requires completed B10 dependencies; pass one or more --depends-on batch IDs"
            )
        for start in range(0, len(chapter_rows), batch_size):
            sequence = start // batch_size + 1
            batches.append(
                {
                    "index": len(batches) + 1,
                    "batch_id": (
                        f"RB_{datetime.now():%Y%m%d}_{_chapter_token(chapter_id)}_"
                        f"B11_ENT_{suffix}_{sequence:03d}"
                    ),
                    "chapter_id": chapter_id,
                    "depends_on_batch_id": batch_dependencies,
                    "state": "planned",
                    "priority": "medium",
                    "objects": chapter_rows[start : start + batch_size],
                    "success_count": 0,
                    "fail_count": 0,
                }
            )
    plan = {
        "schema": "gigahistoria.review_plan",
        "schema_version": PLAN_VERSION,
        "plan_id": plan_id,
        "created_at": created_at,
        "updated_at": created_at,
        "state": "planned",
        "selection": {
            "stage": "B11_cross_chapter_merge",
            "object_type": "entity",
            "data_layer": "knowledge_graph",
            "source": "",
            "chapter": "",
            "statuses": [],
        },
        "candidate_file": candidate_file.resolve().as_posix(),
        "batch_size": batch_size,
        "object_count": len(rows),
        "batches": batches,
    }
    affected_chapters = {
        str(chapter_id)
        for row in rows
        for chapter_id in (
            [row["chapter_id"]]
            + list(row["candidate_payload"].get("member_chapter_ids", []))
        )
        if chapter_id
    }
    invalidation_id = (
        "B11CAND_"
        + sha256_text(
            json.dumps(
                [row["content_hash"] for row in rows],
                ensure_ascii=False,
                sort_keys=True,
            )
        )[:16].upper()
    )
    _invalidate_stage_gates(
        "B11_cross_chapter_merge",
        affected_chapters,
        invalidation_id,
    )
    write_plan(plan)
    return plan


def plan_summary(plan: dict[str, Any]) -> str:
    lines = [
        f"ReviewPlan: {plan['plan_id']}",
        f"State: {plan['state']}",
        f"Stage: {plan['selection']['stage']}",
        f"Objects: {plan['object_count']}",
        f"Batches: {len(plan['batches'])}",
    ]
    for batch in plan["batches"]:
        lines.append(
            f"  {batch['index']:>3}: {batch['batch_id']} "
            f"objects={len(batch['objects'])} state={batch['state']} "
            f"priority={batch.get('priority', 'medium')}"
        )
    return "\n".join(lines)


def set_review_plan_priority(
    plan_id: str,
    batches: str | None,
    priority: str,
) -> dict[str, Any]:
    if priority not in {"high", "medium", "low"}:
        raise ReviewWorkflowError(f"Invalid priority: {priority}")
    plan = read_plan(plan_id)
    chosen = _batch_selector(batches, len(plan["batches"]))
    for batch in plan["batches"]:
        if batch["index"] not in chosen:
            continue
        if batch["state"] not in {"planned", "blocked_dependency", "blocked_data_sync"}:
            raise ReviewWorkflowError(
                f"Batch {batch['index']} is already dispatched; change priority in Base instead"
            )
        batch["priority"] = priority
    plan["updated_at"] = now_text()
    write_plan(plan)
    return plan


def _schema_payload(
    raw: dict[str, Any],
    schema: dict[str, Any],
    index: VaultIndex,
) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    for name, value in raw.items():
        live = schema.get(name)
        if not live or name in {"review_comments", "human_decision"}:
            continue
        converted = convert_value(live, value, index)
        if converted is not None:
            payload[name] = converted
    return payload


def _batch_evidence_snapshot_id(batch: dict[str, Any]) -> str:
    snapshot_ids: set[str] = set()
    for item in batch.get("objects", []):
        explicit = str(item.get("evidence_snapshot_id") or "")
        if explicit:
            snapshot_ids.add(explicit)
        source_path = str(item.get("source_path") or "")
        if not source_path:
            continue
        path = VAULT_ROOT / source_path
        if not path.exists():
            continue
        fields, body = read_note(path)
        field_snapshot = str(fields.get("evidence_snapshot_id") or "")
        if field_snapshot:
            snapshot_ids.add(field_snapshot)
        snapshot_ids.update(re.findall(r"\bECS_[A-Z0-9]+\b", body))
    if len(snapshot_ids) > 1:
        raise ReviewWorkflowError(
            f"ReviewBatch mixes Evidence snapshots: {sorted(snapshot_ids)}"
        )
    return next(iter(snapshot_ids), "")


def _safe_object_file_name(object_id: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", object_id).strip("._")
    return safe or sha256_text(object_id)[:20]


def _latest_review_path(object_type: str, object_id: str) -> Path:
    return (
        CONTROL_ROOT
        / "review_latest"
        / object_type
        / f"{_safe_object_file_name(object_id)}.json"
    )


def _next_review_round(object_type: str, object_id: str) -> int:
    path = _latest_review_path(object_type, object_id)
    if not path.exists():
        return 1
    try:
        latest = json.loads(path.read_text(encoding="utf-8"))
        return max(1, int(latest.get("review_round", 0)) + 1)
    except (json.JSONDecodeError, TypeError, ValueError):
        raise ReviewWorkflowError(f"Invalid latest review snapshot: {path}")


def _active_queue(
    stage: str,
    object_type: str,
    object_id: str,
    current_batch_id: str,
) -> Path | None:
    root = VAULT_ROOT / "13_review" / "review_queue" / stage
    for path in iter_notes(root):
        fields, _ = read_note(path)
        if (
            fields.get("object_type") == object_type
            and str(fields.get("object_id", "")) == object_id
            and str(fields.get("batch_id", "")) != current_batch_id
            and fields.get("review_status") in {"pending_review", "machine_checking"}
            and not fields.get("applied_decision")
        ):
            return path
    return None


def _queue_id(stage: str, object_id: str, review_round: int = 1) -> str:
    return (
        f"RQ_{stage.split('_', 1)[0]}_"
        f"{sha256_text(stage + '|' + object_id)[:16].upper()}_R{review_round:03d}"
    )


def _remote_record_ids(
    client: ReviewPlatformClient,
    spec: TableSpec,
    key_field: str,
    filter_json: dict[str, Any] | None = None,
) -> dict[str, str]:
    result: dict[str, str] = {}
    for row in client.record_list(spec, [key_field], filter_json):
        fields = row.get("fields", row)
        key = str(unwrap_cell(fields.get(key_field, "")))
        record_id = str(row.get("record_id", ""))
        if not key or not record_id:
            continue
        if key in result and result[key] != record_id:
            raise ReviewWorkflowError(
                f"Duplicate remote {key_field} value prevents safe retry: {key}"
            )
        result[key] = record_id
    return result


def _wait_for_remote_record_id(
    client: ReviewPlatformClient,
    spec: TableSpec,
    key_field: str,
    key_value: str,
    attempts: int = 5,
) -> str:
    for attempt in range(attempts):
        record_id = _remote_record_ids(client, spec, key_field).get(key_value, "")
        if record_id:
            return record_id
        if attempt + 1 < attempts:
            time.sleep(1)
    return ""


def _local_batch_statuses(batch_ids: Iterable[str]) -> dict[str, str]:
    wanted = set(batch_ids)
    result: dict[str, str] = {}
    for path in iter_notes(VAULT_ROOT / "13_review" / "review_batch"):
        fields, _ = read_note(path)
        batch_id = str(fields.get("batch_id", ""))
        if batch_id in wanted:
            result[batch_id] = str(fields.get("status", ""))
    return result


def _check_dependencies(dependencies: list[str]) -> list[str]:
    statuses = _local_batch_statuses(dependencies)
    return [
        batch_id
        for batch_id in dependencies
        if statuses.get(batch_id) not in {"completed", "archived"}
    ]


def _local_queue_rows(stage: str, batch_id: str) -> list[dict[str, Any]]:
    return [
        read_note(path)[0]
        for path in iter_notes(
            VAULT_ROOT / "13_review" / "review_queue" / stage / batch_id
        )
    ]


def _completed_scope_object_rows(
    stage: str,
    chapter_id: str,
    source: str = "",
    chapter: str = "",
    dependency_index: dict[str, Any] | None = None,
) -> list[dict[str, Any]] | None:
    """Return the complete current stage scope, or None while any object is unfinished."""
    object_type, _data_layer = PIPELINE_STAGES[stage]
    spec = TYPE_TO_SPEC[object_type]
    rows: list[dict[str, Any]] = []
    dependency_index = dependency_index or review_dependency_index()
    for path in iter_notes(VAULT_ROOT / spec.directory):
        fields, body = read_note(path)
        if fields.get("type") != object_type:
            continue
        if not _eligible_stage_object(stage, fields, dependency_index):
            continue
        scope = _scope(path, fields)
        if chapter_id != "GLOBAL" and scope["chapter_id"] != chapter_id:
            continue
        if not _matches_scope(scope, source or None, chapter or None):
            continue
        decision = _stage_status(fields, stage)
        if decision not in FINAL_DECISIONS:
            return None
        if stage == "P1_package_delivery" and not (
            decision == "approved"
            and fields.get("client_delivery_status") == "completed"
            and fields.get("status") == "delivered"
        ):
            return None
        rows.append(
            {
                "object_type": object_type,
                "object_id": str(fields.get(spec.id_field) or path.stem),
                "source_path": path.relative_to(VAULT_ROOT).as_posix(),
                "decision": decision,
                "content_hash": content_hash(
                    fields,
                    body,
                    _review_hash_ignored(stage),
                ),
            }
        )
    if not rows:
        return None
    return sorted(
        rows,
        key=lambda row: (
            row["object_type"],
            row["object_id"],
            row["source_path"],
        ),
    )


def _applied_stage_coverage(stage: str) -> set[tuple[str, str, str]]:
    covered: set[tuple[str, str, str]] = set()
    for path in iter_notes(VAULT_ROOT / "13_review" / "review_queue" / stage):
        fields, _body = read_note(path)
        decision = str(fields.get("applied_decision", ""))
        if (
            fields.get("local_apply_status") != "applied"
            or decision not in FINAL_DECISIONS
        ):
            continue
        covered.add(
            (
                str(fields.get("source_path", "")),
                decision,
                str(
                    fields.get("applied_content_hash")
                    or fields.get("content_hash")
                    or ""
                ),
            )
        )
    return covered


def _scope_has_applied_review_coverage(
    stage: str,
    objects: list[dict[str, Any]],
) -> bool:
    covered = _applied_stage_coverage(stage)
    return all(
        (row["source_path"], row["decision"], row["content_hash"]) in covered
        for row in objects
    )


def _b11_gate_object_rows(batches: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows = []
    for batch in batches:
        for queue in _local_queue_rows(
            "B11_cross_chapter_merge", str(batch["batch_id"])
        ):
            decision = str(queue.get("applied_decision", ""))
            if (
                queue.get("local_apply_status") != "applied"
                or decision not in FINAL_DECISIONS
            ):
                continue
            rows.append(
                {
                    "object_type": "entity_merge_candidate",
                    "object_id": str(queue.get("object_id", "")),
                    "source_path": "",
                    "decision": decision,
                    "content_hash": str(queue.get("content_hash", "")),
                }
            )
    return sorted(rows, key=lambda row: row["object_id"])


def validate_stage_gate(
    chapter_id: str,
    stage: str,
    persist: bool = True,
    dependency_index: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    gate = read_stage_gate(chapter_id, stage)
    if not gate or gate.get("state") != "completed":
        return gate
    if stage == "B11_cross_chapter_merge":
        current_objects = _b11_gate_object_rows(
            [{"batch_id": batch_id} for batch_id in gate.get("batch_ids", [])]
        )
    else:
        current_objects = _completed_scope_object_rows(
            stage,
            chapter_id,
            str(gate.get("source", "")),
            str(gate.get("chapter", "")),
            dependency_index,
        )
    current_hash = (
        sha256_text(json.dumps(current_objects, ensure_ascii=False, sort_keys=True))
        if current_objects is not None
        else ""
    )
    if current_hash == str(gate.get("snapshot_hash", "")):
        return gate
    stale_id = (
        "STALE_"
        + sha256_text(
            f"{chapter_id}|{stage}|{gate.get('snapshot_hash', '')}|{current_hash}"
        )[:20].upper()
    )
    if persist:
        _invalidate_stage_gates(stage, [chapter_id], stale_id)
        return read_stage_gate(chapter_id, stage)
    stale_gate = dict(gate)
    stale_gate["previous_state"] = gate.get("state", "")
    stale_gate["state"] = "invalidated"
    stale_gate["reason"] = f"current stage scope no longer matches {stale_id}"
    stale_gate["invalidated_by_event_id"] = stale_id
    return stale_gate


def _write_completed_stage_gates(plan: dict[str, Any]) -> int:
    stage = str(plan["selection"]["stage"])
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for batch in plan["batches"]:
        grouped[str(batch.get("chapter_id") or "GLOBAL")].append(batch)
    written = 0
    for chapter_id, batches in grouped.items():
        if not all(batch.get("state") == "applied" for batch in batches):
            continue
        queue_rows = [
            row
            for batch in batches
            for row in _local_queue_rows(stage, str(batch["batch_id"]))
        ]
        if not queue_rows or any(
            not row.get("applied_decision")
            or row.get("local_apply_status") != "applied"
            or row.get("applied_decision") == "needs_revision"
            for row in queue_rows
        ):
            continue
        sample = next(
            (item for batch in batches for item in batch.get("objects", [])),
            {},
        )
        if stage == "B11_cross_chapter_merge":
            objects = _b11_gate_object_rows(batches)
            if not objects:
                continue
        else:
            objects = _completed_scope_object_rows(
                stage,
                chapter_id,
                str(sample.get("source_name", "")),
                str(sample.get("chapter_title", "")),
            )
            if objects is None or not _scope_has_applied_review_coverage(
                stage, objects
            ):
                continue
        snapshot_hash = sha256_text(
            json.dumps(objects, ensure_ascii=False, sort_keys=True)
        )
        _write_stage_gate(
            {
                "schema": "gigahistoria.stage_gate",
                "schema_version": 1,
                "stage": stage,
                "chapter_id": chapter_id,
                "source": str(sample.get("source_name", "")),
                "chapter": str(sample.get("chapter_title", "")),
                "state": "completed",
                "reason": "",
                "plan_id": str(plan["plan_id"]),
                "batch_ids": [str(batch["batch_id"]) for batch in batches],
                "objects": objects,
                "snapshot_hash": snapshot_hash,
                "completed_at": now_text(),
            }
        )
        written += 1
    return written


def _backfill_stage_gate(
    stage: str,
    chapter_id: str,
    dependencies: list[str],
    persist: bool = True,
) -> dict[str, Any] | None:
    if not dependencies or _check_dependencies(dependencies):
        return None
    batch_fields: list[dict[str, Any]] = []
    for path in iter_notes(VAULT_ROOT / "13_review" / "review_batch"):
        fields, _body = read_note(path)
        if str(fields.get("batch_id", "")) in dependencies:
            batch_fields.append(fields)
    if len(batch_fields) != len(set(dependencies)):
        return None
    if any(int(fields.get("needs_revision_count", 0) or 0) for fields in batch_fields):
        return None
    sample_fields = batch_fields[0]
    if stage == "B11_cross_chapter_merge":
        objects = _b11_gate_object_rows(
            [{"batch_id": batch_id} for batch_id in dependencies]
        )
        if not objects:
            return None
    else:
        objects = _completed_scope_object_rows(
            stage,
            chapter_id,
            str(sample_fields.get("source_name", "")),
            str(sample_fields.get("chapter_title", "")),
        )
        if objects is None or not _scope_has_applied_review_coverage(stage, objects):
            return None
    payload = {
        "schema": "gigahistoria.stage_gate",
        "schema_version": 1,
        "stage": stage,
        "chapter_id": chapter_id,
        "source": "",
        "chapter": "",
        "state": "completed",
        "reason": "backfilled from completed local ReviewBatch records",
        "plan_id": str(batch_fields[0].get("review_plan_id", "")),
        "batch_ids": sorted(set(dependencies)),
        "objects": objects,
        "snapshot_hash": sha256_text(
            json.dumps(objects, ensure_ascii=False, sort_keys=True)
        ),
        "completed_at": str(
            max(
                (fields.get("completed_at") or fields.get("started_at") or now_text())
                for fields in batch_fields
            )
        ),
    }
    if persist:
        _write_stage_gate(payload)
    return payload


def _require_previous_stage_gate(
    stage: str,
    chapter_id: str,
    dependencies: list[str],
    allow_backfill: bool = True,
) -> dict[str, Any] | None:
    previous = STAGE_DEPENDENCIES.get(stage)
    if not previous:
        return None
    gate = validate_stage_gate(chapter_id, previous)
    if not gate:
        gate = _backfill_stage_gate(
            previous,
            chapter_id,
            dependencies,
            persist=allow_backfill,
        )
    if not gate or gate.get("state") not in {"completed", "not_applicable"}:
        state = gate.get("state", "missing") if gate else "missing"
        raise ReviewWorkflowError(
            f"Previous stage gate {previous} for {chapter_id} is {state}"
        )
    return gate


def _write_model_run(
    client: ReviewPlatformClient,
    batch: dict[str, Any],
    started_at: str,
    completed_at: str,
    failed: int,
) -> None:
    run_id = f"MR_{batch['batch_id']}"
    fields = {
        "type": "model_run",
        "run_id": run_id,
        "model_name": "gigahistoria-rule-review",
        "model_version": "3.1",
        "model_provider": "other",
        "task_type": "verification",
        "object_id": "",
        "chapter_id": batch["chapter_id"],
        "batch_id": batch["batch_id"],
        "prompt_version": "rules-v3",
        "input_tokens": 0,
        "output_tokens": 0,
        "cost_cny": 0,
        "status": "failed" if failed else "completed",
        "started_at": started_at,
        "completed_at": completed_at,
        "error_message": f"{failed} records failed" if failed else "",
        "notes": (
            "Batch-scoped deterministic rule precheck; no model call, "
            "so token and cost fields are zero."
        ),
    }
    payload = {
        key: value
        for key, value in fields.items()
        if key != "type" and value not in ("", None)
    }
    model_spec = REVIEW_TABLES["model_run"]
    record_id = _remote_record_ids(client, model_spec, "run_id").get(run_id, "")
    result = client.record_upsert(model_spec, payload, record_id)
    record_id = record_id or extract_record_id(result)
    if not record_id:
        record_id = _wait_for_remote_record_id(
            client,
            model_spec,
            "run_id",
            run_id,
        )
    if not record_id:
        raise ReviewWorkflowError(f"ModelRun create returned no record ID: {run_id}")
    fields["feishu_record_id"] = record_id
    write_note(
        model_run_path("verification", run_id, completed_at),
        fields,
        (
            f"# ModelRun {run_id}\n\n"
            "Batch-scoped deterministic rule precheck. No model is called; "
            "token and cost fields are therefore zero."
        ),
    )


def dispatch_review_plan(
    client: ReviewPlatformClient,
    plan_id: str,
    batches: str | None = None,
    dry_run: bool = False,
    reviewer_id: str | None = None,
) -> dict[str, int]:
    if reviewer_id and not reviewer_id.startswith("ou_"):
        raise ReviewWorkflowError(
            "reviewer_id must be a Feishu open_id beginning with 'ou_'"
        )
    plan = read_plan(plan_id)
    chosen = _batch_selector(batches, len(plan["batches"]))
    queue_spec = REVIEW_TABLES["review_queue"]
    batch_spec = REVIEW_TABLES["review_batch"]
    queue_schema = client.fields(queue_spec) if not dry_run else {}
    batch_schema = client.fields(batch_spec) if not dry_run else {}
    index = VaultIndex()
    result_counts = {"batches": 0, "objects": 0, "failed": 0, "blocked": 0}

    dispatchable_states = {
        "planned",
        "partial",
        "blocked_dependency",
        "blocked_data_sync",
        "blocked_stage_gate",
        "blocked_snapshot",
        "dispatching",
    }
    for batch in plan["batches"]:
        if batch["index"] not in chosen or batch["state"] not in dispatchable_states:
            continue
        try:
            _require_previous_stage_gate(
                str(plan["selection"]["stage"]),
                str(batch.get("chapter_id") or "GLOBAL"),
                list(batch.get("depends_on_batch_id", [])),
                allow_backfill=not dry_run,
            )
        except ReviewWorkflowError as exc:
            if not dry_run:
                batch["state"] = "blocked_stage_gate"
                batch["stage_gate_error"] = str(exc)
            result_counts["blocked"] += len(batch["objects"])
            continue
        if plan["selection"]["stage"] in {
            "B8_evidence",
            "B9_confidence",
            "P1_package_delivery",
        }:
            snapshot_id = _batch_evidence_snapshot_id(batch)
            if not snapshot_id:
                if not dry_run:
                    batch["state"] = "blocked_snapshot"
                    batch["snapshot_error"] = "missing evidence snapshot"
                result_counts["blocked"] += len(batch["objects"])
                continue
            try:
                from evidence_workflow import validate_snapshot_integrity

                validate_snapshot_integrity(snapshot_id)
            except (RuntimeError, KeyError, OSError) as exc:
                if not dry_run:
                    batch["state"] = "blocked_snapshot"
                    batch["snapshot_error"] = str(exc)
                result_counts["blocked"] += len(batch["objects"])
                continue
        stale: list[str] = []
        is_b11 = plan["selection"]["stage"] == "B11_cross_chapter_merge"
        for item in batch["objects"]:
            previous_object_status = ""
            if is_b11:
                payload = item["candidate_payload"]
                current_hash = sha256_text(
                    json.dumps(
                        payload,
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    )
                )
                if current_hash != item["content_hash"]:
                    stale.append(item["object_id"])
                member_hashes: dict[str, str] = {}
                for entity_path in payload.get("member_entity_paths", {}).values():
                    path = VAULT_ROOT / str(entity_path)
                    if not path.exists():
                        stale.append(str(entity_path))
                        continue
                    fields, body = read_note(path)
                    entity_id = str(fields.get("entity_id", path.stem))
                    member_hashes[entity_id] = content_hash(
                        fields, body, REVIEW_HASH_IGNORED
                    )
                member_snapshot = sha256_text(
                    json.dumps(member_hashes, ensure_ascii=False, sort_keys=True)
                )
                if member_snapshot != payload.get("before_hash"):
                    stale.append(item["object_id"])
                continue
            path = VAULT_ROOT / item["source_path"]
            fields, body = read_note(path)
            current_hash = content_hash(
                fields,
                body,
                _review_hash_ignored(plan["selection"]["stage"]),
            )
            if current_hash != item["content_hash"]:
                stale.append(item["source_path"])
        if stale:
            batch["state"] = "stale"
            batch["stale_objects"] = stale
            result_counts["failed"] += len(stale)
            continue
        pending_dependencies = _check_dependencies(batch["depends_on_batch_id"])
        if pending_dependencies:
            if not dry_run:
                batch["state"] = "blocked_dependency"
                batch["pending_dependencies"] = pending_dependencies
            result_counts["blocked"] += len(batch["objects"])
            continue
        if dry_run:
            result_counts["batches"] += 1
            result_counts["objects"] += len(batch["objects"])
            continue

        started_at = str(batch.get("started_at") or now_text())
        batch["state"] = "dispatching"
        batch["started_at"] = started_at
        write_plan(plan)
        raw_batch = {
            "batch_id": batch["batch_id"],
            "review_plan_id": plan_id,
            "batch_type": "push",
            "object_type": plan["selection"]["object_type"],
            "data_layer": plan["selection"]["data_layer"],
            "pipeline_stage": plan["selection"]["stage"],
            "chapter_id": batch["chapter_id"],
            "depends_on_batch_id": json.dumps(
                batch["depends_on_batch_id"], ensure_ascii=False
            ),
            "operator": os.environ.get("USERNAME", "script"),
            "total_count": len(batch["objects"]),
            "approved_count": 0,
            "rejected_count": 0,
            "needs_revision_count": 0,
            "fail_count": 0,
            "success_count": 0,
            "status": "running",
            "started_at": started_at,
            "notes": f"Local ReviewPlan {plan_id}",
        }
        if plan["selection"]["stage"] in {
            "B8_evidence",
            "B9_confidence",
            "P1_package_delivery",
        }:
            evidence_snapshot_id = _batch_evidence_snapshot_id(batch)
            if evidence_snapshot_id:
                raw_batch["evidence_snapshot_id"] = evidence_snapshot_id
        if reviewer_id:
            raw_batch["reviewer"] = [{"id": reviewer_id}]
        batch_record_id = str(batch.get("review_batch_record_id", ""))
        remote_batch_id = _remote_record_ids(
            client,
            batch_spec,
            "batch_id",
        ).get(batch["batch_id"], "")
        if batch_record_id and remote_batch_id and batch_record_id != remote_batch_id:
            raise ReviewWorkflowError(
                f"Local and remote ReviewBatch IDs disagree: {batch['batch_id']}"
            )
        batch_record_id = batch_record_id or remote_batch_id
        if not batch_record_id:
            batch_payload = _schema_payload(raw_batch, batch_schema, index)
            batch_result = client.record_upsert(batch_spec, batch_payload)
            batch_record_id = extract_record_id(batch_result)
            if not batch_record_id:
                batch_record_id = _wait_for_remote_record_id(
                    client,
                    batch_spec,
                    "batch_id",
                    batch["batch_id"],
                )
            if not batch_record_id:
                raise ReviewWorkflowError(
                    f"ReviewBatch create returned no record ID: {batch['batch_id']}"
                )
        if batch.get("review_batch_record_id") != batch_record_id:
            batch["review_batch_record_id"] = batch_record_id
            write_plan(plan)
        batch_metadata = {
            "review_plan_id": plan_id,
            "evidence_snapshot_id": raw_batch.get("evidence_snapshot_id", ""),
        }
        if reviewer_id:
            batch_metadata["reviewer"] = [{"id": reviewer_id}]
        metadata_patch = _schema_payload(
            batch_metadata,
            batch_schema,
            index,
        )
        if metadata_patch:
            client.record_upsert(batch_spec, metadata_patch, batch_record_id)
        if reviewer_id:
            batch["reviewer_id"] = reviewer_id
            write_plan(plan)

        prepared: list[tuple[Path, dict[str, Any], dict[str, Any], str]] = []
        existing = 0
        remote_queue_ids = _remote_record_ids(
            client,
            queue_spec,
            "queue_id",
            {
                "logic": "and",
                "conditions": [["batch_id", "==", batch["batch_id"]]],
            },
        )
        for item in batch["objects"]:
            if is_b11:
                path = VAULT_ROOT
                digest = item["content_hash"]
                candidate_payload = item["candidate_payload"]
                preview = (
                    f"拟保留 {candidate_payload['proposed_survivor_id']}；"
                    f"归并成员 {', '.join(candidate_payload['member_entity_ids'])}"
                )
                raw_queue = {
                    "object_type": "entity",
                    "object_title": f"实体归并候选 {item['object_id']}",
                    "object_id": item["object_id"],
                    "content_preview": preview,
                    "detail_payload": json.dumps(
                        candidate_payload, ensure_ascii=False, sort_keys=True
                    ),
                    "machine_review_notes": "候选结构校验通过；必须人工确认，不自动归并。",
                    "machine_review_status": "passed",
                    "machine_review_confidence": str(
                        candidate_payload.get("confidence", "B")
                    ),
                    "machine_review_model": "gigahistoria-b11-candidate-validator",
                    "machine_review_date": now_text(),
                    "chapter_title": item.get("chapter_title", ""),
                    "chapter_id": item.get("chapter_id", ""),
                    "batch_id": batch["batch_id"],
                    "content_version": item.get("content_version", "1"),
                    "content_hash": digest,
                    "pushed_at": now_text(),
                }
            else:
                path = VAULT_ROOT / item["source_path"]
                spec = TYPE_TO_SPEC[plan["selection"]["object_type"]]
                checking_fields, checking_body = read_note(path)
                previous_object_status = str(
                    item.get("previous_review_status", "")
                ) or _stage_status(checking_fields, plan["selection"]["stage"])
                if not item.get("previous_review_status"):
                    item["previous_review_status"] = previous_object_status
                    write_plan(plan)
                raw_queue, digest = review_record(
                    path,
                    spec,
                    batch["batch_id"],
                    plan["selection"]["stage"],
                )
                digest = content_hash(
                    checking_fields,
                    checking_body,
                    _review_hash_ignored(plan["selection"]["stage"]),
                )
                raw_queue["content_hash"] = digest
            object_id = str(
                raw_queue.get("object_id")
                or item.get("object_id")
                or Path(str(item.get("source_path", "object"))).stem
            )
            active_queue = _active_queue(
                plan["selection"]["stage"],
                plan["selection"]["object_type"],
                object_id,
                batch["batch_id"],
            )
            if active_queue:
                raise ReviewWorkflowError(
                    f"Object already has an active review queue: "
                    f"{active_queue.relative_to(VAULT_ROOT)}"
                )
            review_round = _next_review_round(
                plan["selection"]["object_type"],
                object_id,
            )
            queue_id = _queue_id(
                plan["selection"]["stage"],
                object_id,
                review_round,
            )
            local_queue_path = review_queue_path(
                plan["selection"]["stage"], batch["batch_id"], queue_id
            )
            raw_queue.update(
                {
                    "queue_id": queue_id,
                    "pipeline_stage": plan["selection"]["stage"],
                    "data_layer": plan["selection"]["data_layer"],
                    "review_status": (
                        "pending_review"
                        if raw_queue.get("machine_review_status") == "passed"
                        else "machine_failed"
                    ),
                    "priority": batch.get("priority", "medium"),
                    "assignment_status": "assigned" if reviewer_id else "unassigned",
                    "review_round": review_round,
                    "sync_status": "synced",
                    "local_apply_status": "pending",
                }
            )
            if not is_b11:
                raw_queue["object_previous_review_status"] = previous_object_status
            if reviewer_id:
                raw_queue["assignee"] = [{"id": reviewer_id}]
                raw_queue["assignment_date"] = now_text()
            assignment_patch = _schema_payload(
                {
                    "assignee": raw_queue.get("assignee"),
                    "assignment_date": raw_queue.get("assignment_date"),
                    "assignment_status": raw_queue["assignment_status"],
                    "local_apply_status": raw_queue["local_apply_status"],
                },
                queue_schema,
                index,
            )
            if local_queue_path.exists():
                local_fields, local_body = read_note(local_queue_path)
                if local_fields.get("feishu_record_id"):
                    if reviewer_id:
                        client.record_upsert(
                            queue_spec,
                            assignment_patch,
                            str(local_fields["feishu_record_id"]),
                        )
                        local_fields.update(
                            {
                                "assignee": raw_queue["assignee"],
                                "assignment_date": raw_queue["assignment_date"],
                                "assignment_status": "assigned",
                                "local_apply_status": "pending",
                            }
                        )
                        write_note(local_queue_path, local_fields, local_body)
                    if not is_b11:
                        _mark_dispatched_object(
                            path,
                            plan["selection"]["stage"],
                            raw_queue["review_status"],
                        )
                    existing += 1
                    continue
            remote_queue_record_id = remote_queue_ids.get(queue_id, "")
            if remote_queue_record_id:
                if reviewer_id:
                    client.record_upsert(
                        queue_spec,
                        assignment_patch,
                        remote_queue_record_id,
                    )
                queue_fields = {
                    "type": "review_queue",
                    **raw_queue,
                    "review_comments": "",
                    "human_decision": "",
                    "feishu_record_id": remote_queue_record_id,
                    "review_batch_record_id": batch_record_id,
                    "object_content_hash": digest,
                }
                for field_name in queue_schema:
                    queue_fields.setdefault(field_name, "")
                write_note(
                    local_queue_path,
                    queue_fields,
                    f"# ReviewQueue {queue_id}\n\n- Object: `{path.relative_to(VAULT_ROOT)}`",
                )
                if not is_b11:
                    _mark_dispatched_object(
                        path,
                        plan["selection"]["stage"],
                        raw_queue["review_status"],
                    )
                existing += 1
                continue
            payload = _schema_payload(raw_queue, queue_schema, index)
            prepared.append((path, raw_queue, payload, digest))

        created = existing
        failed = 0
        transfer_log_path = CONTROL_ROOT / "transfer_logs" / f"{batch['batch_id']}.json"
        if transfer_log_path.exists():
            transfer_log = json.loads(transfer_log_path.read_text(encoding="utf-8"))
        else:
            transfer_log = {
                "schema": "gigahistoria.transfer_log",
                "batch_id": batch["batch_id"],
                "plan_id": plan_id,
                "created_at": now_text(),
                "updated_at": now_text(),
                "attempts": [],
            }
        attempt = {
            "attempt_number": len(transfer_log.get("attempts", [])) + 1,
            "started_at": now_text(),
            "chunks": [],
        }
        for start in range(0, len(prepared), 200):
            chunk = prepared[start : start + 200]
            names = sorted({name for _, _, payload, _ in chunk for name in payload})
            chunk_log = {
                "chunk_index": start // 200 + 1,
                "start": start,
                "count": len(chunk),
                "attempted_at": now_text(),
                "status": "running",
                "error": "",
                "queue_ids": [str(raw["queue_id"]) for _, raw, _, _ in chunk],
            }
            try:
                response = client.batch_create(
                    queue_spec,
                    names,
                    [
                        [payload.get(name) for name in names]
                        for _, _, payload, _ in chunk
                    ],
                )
                record_ids = extract_batch_ids(response)
                if len(record_ids) != len(chunk):
                    raise LarkError(
                        f"ReviewQueue create returned {len(record_ids)} IDs for {len(chunk)} rows"
                    )
                for (object_path, raw_queue, _payload, digest), record_id in zip(
                    chunk, record_ids
                ):
                    queue_fields = {
                        "type": "review_queue",
                        **raw_queue,
                        "review_comments": "",
                        "human_decision": "",
                        "feishu_record_id": record_id,
                        "review_batch_record_id": batch_record_id,
                        "object_content_hash": digest,
                    }
                    for field_name in queue_schema:
                        queue_fields.setdefault(field_name, "")
                    write_note(
                        review_queue_path(
                            plan["selection"]["stage"],
                            batch["batch_id"],
                            raw_queue["queue_id"],
                        ),
                        queue_fields,
                        f"# ReviewQueue {raw_queue['queue_id']}\n\n- Object: `{object_path.relative_to(VAULT_ROOT)}`",
                    )
                    if plan["selection"]["stage"] != "B11_entity_merge":
                        _mark_dispatched_object(
                            object_path,
                            plan["selection"]["stage"],
                            raw_queue["review_status"],
                        )
                    created += 1
                chunk_log["status"] = "completed"
                chunk_log["record_ids"] = record_ids
            except LarkError as exc:
                failed += len(chunk)
                chunk_log["status"] = "failed"
                chunk_log["error"] = str(exc)
            attempt["chunks"].append(chunk_log)
            transfer_log["updated_at"] = now_text()
            transfer_log["attempts"] = [
                *transfer_log.get("attempts", []),
                attempt,
            ]
            atomic_write_json(transfer_log_path, transfer_log)
            transfer_log["attempts"] = transfer_log["attempts"][:-1]
        attempt["completed_at"] = now_text()
        attempt["status"] = (
            "completed" if failed == 0 else ("failed" if created == 0 else "partial")
        )
        transfer_log["attempts"] = [
            *transfer_log.get("attempts", []),
            attempt,
        ]
        transfer_log["updated_at"] = now_text()
        atomic_write_json(transfer_log_path, transfer_log)

        transfer_status = (
            "running" if failed == 0 else ("failed" if created == 0 else "partial")
        )
        completed_at = now_text()
        client.record_upsert(
            batch_spec,
            {
                "success_count": created,
                "fail_count": failed,
                "status": transfer_status,
            },
            batch_record_id,
        )
        batch_fields = {
            "type": "review_batch",
            **raw_batch,
            "success_count": created,
            "fail_count": failed,
            "status": transfer_status,
            "completed_at": "",
            "feishu_record_id": batch_record_id,
            "review_plan_id": plan_id,
        }
        for field_name in batch_schema:
            batch_fields.setdefault(field_name, "")
        write_note(
            review_batch_path(
                plan["selection"]["stage"], batch["batch_id"], started_at
            ),
            batch_fields,
            f"# ReviewBatch {batch['batch_id']}\n\nCreated from local ReviewPlan `{plan_id}`.",
        )
        _write_model_run(client, batch, started_at, completed_at, failed)
        batch.update(
            {
                "state": "dispatched" if failed == 0 else "partial",
                "success_count": created,
                "fail_count": failed,
                "review_batch_record_id": batch_record_id,
            }
        )
        result_counts["batches"] += 1
        result_counts["objects"] += created
        result_counts["failed"] += failed
        write_plan(plan)

    if dry_run:
        return result_counts

    states = {batch["state"] for batch in plan["batches"]}
    if states <= {"dispatched", "reviewing", "review_completed"}:
        plan["state"] = "dispatched"
    elif "stale" in states:
        plan["state"] = "stale"
    elif states & {"blocked_dependency", "blocked_data_sync"}:
        plan["state"] = "blocked"
    else:
        plan["state"] = "partial"
    plan["updated_at"] = now_text()
    write_plan(plan)
    return result_counts


def _queue_rows_for_batch(
    client: ReviewPlatformClient, batch_id: str
) -> dict[str, dict[str, Any]]:
    rows = client.record_list(
        REVIEW_TABLES["review_queue"],
        [
            "queue_id",
            "human_decision",
            "review_comments",
            "review_status",
            "content_hash",
            "reviewer",
            "reviewed_at",
            "assignee",
            "assignment_status",
            "local_apply_status",
            "applied_at",
        ],
        {"logic": "and", "conditions": [["batch_id", "==", batch_id]]},
    )
    result: dict[str, dict[str, Any]] = {}
    for row in rows:
        fields = row.get("fields", row)
        queue_id = str(unwrap_cell(fields.get("queue_id", "")))
        if queue_id:
            result[queue_id] = {
                "record_id": str(row.get("record_id", "")),
                **{name: unwrap_cell(value) for name, value in fields.items()},
            }
    return result


def _review_history_path(object_type: str, object_id: str) -> Path:
    return (
        CONTROL_ROOT
        / "review_history"
        / object_type
        / f"{_safe_object_file_name(object_id)}.ndjson"
    )


def _save_review_event(event: dict[str, Any]) -> None:
    object_type = str(event["object_type"])
    object_id = str(event["object_id"])
    path = _review_history_path(object_type, object_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    event_id = str(event["review_event_id"])
    if not any(
        json.loads(line).get("review_event_id") == event_id
        for line in existing.splitlines()
        if line.strip()
    ):
        temp = path.with_suffix(".tmp")
        temp.write_text(
            existing + json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        replace_with_retry(temp, path)

    latest_path = _latest_review_path(object_type, object_id)
    latest_path.parent.mkdir(parents=True, exist_ok=True)
    latest_temp = latest_path.with_suffix(".tmp")
    latest_temp.write_text(
        json.dumps(event, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    replace_with_retry(latest_temp, latest_path)


@contextmanager
def _local_transaction(
    event_id: str,
    affected_paths: Iterable[Path],
):
    snapshot_path = CONTROL_ROOT / "transactions" / f"{event_id}.json"
    journal_path = CONTROL_ROOT / "transactions" / "events" / f"{event_id}.json"
    snapshot_files(VAULT_ROOT, affected_paths, snapshot_path)
    journal = {
        "schema": "gigahistoria.local_transaction",
        "event_id": event_id,
        "state": "prepared",
        "snapshot_path": snapshot_path.relative_to(VAULT_ROOT).as_posix(),
        "created_at": now_text(),
        "updated_at": now_text(),
        "error": "",
    }
    atomic_write_json(journal_path, journal)
    try:
        journal["state"] = "applying"
        journal["updated_at"] = now_text()
        atomic_write_json(journal_path, journal)
        yield snapshot_path
    except Exception as exc:
        restore_snapshot(VAULT_ROOT, snapshot_path)
        journal["state"] = "rolled_back"
        journal["updated_at"] = now_text()
        journal["error"] = str(exc)
        atomic_write_json(journal_path, journal)
        raise
    else:
        journal["state"] = "committed"
        journal["updated_at"] = now_text()
        atomic_write_json(journal_path, journal)


def refresh_reviews(
    client: ReviewPlatformClient,
    plan_id: str,
    batches: str | None = None,
    apply: bool = False,
    reviewer_id: str | None = None,
) -> dict[str, int]:
    plan = read_plan(plan_id)
    chosen = _batch_selector(batches, len(plan["batches"]))
    pulled_at = now_text()
    counts = {
        "approved": 0,
        "rejected": 0,
        "needs_revision": 0,
        "incomplete": 0,
        "conflicts": 0,
        "applied": 0,
    }
    queue_spec = REVIEW_TABLES["review_queue"]
    batch_spec = REVIEW_TABLES["review_batch"]

    for batch in plan["batches"]:
        if batch["index"] not in chosen or batch["state"] not in {
            "dispatched",
            "reviewing",
            "review_completed",
            "partial",
        }:
            continue
        batch_counts_before = counts.copy()
        remote_rows = _queue_rows_for_batch(client, batch["batch_id"])
        decision_records: dict[tuple[str, str], list[str]] = defaultdict(list)
        reviewed_at = pulled_at
        local_queue_paths = list(
            iter_notes(
                VAULT_ROOT
                / "13_review"
                / "review_queue"
                / plan["selection"]["stage"]
                / batch["batch_id"]
            )
        )
        for path in local_queue_paths:
            fields, body = read_note(path)
            remote = remote_rows.get(str(fields.get("queue_id", "")), {})
            decision = str(remote.get("human_decision", "") or "")
            comments = str(remote.get("review_comments", "") or "").strip()
            if decision not in ALL_DECISIONS or not comments:
                counts["incomplete"] += 1
                continue
            fields["human_decision"] = decision
            fields["review_comments"] = comments
            fields["review_status"] = decision
            fields["review_sync_status"] = "decision_pulled"
            fields["decision_pulled_at"] = reviewed_at
            effective_reviewer = (
                reviewer_id
                or _user_open_id(remote.get("reviewer"))
                or _user_open_id(remote.get("assignee"))
            )
            if effective_reviewer:
                fields["reviewer"] = effective_reviewer
            fields["reviewed_at"] = str(remote.get("reviewed_at") or reviewed_at)
            fields["assignment_status"] = "completed"
            fields["local_apply_status"] = "decision_pulled"
            write_note(path, fields, body)
            counts[decision] += 1
            record_id = str(
                remote.get("record_id") or fields.get("feishu_record_id", "")
            )
            if record_id:
                decision_records[(decision, effective_reviewer)].append(record_id)

        for (decision, effective_reviewer), record_ids in decision_records.items():
            queue_patch: dict[str, Any] = {
                "review_status": decision,
                "sync_status": "synced",
                "assignment_status": "completed",
                "reviewed_at": reviewed_at,
                "local_apply_status": "decision_pulled",
            }
            if effective_reviewer:
                queue_patch["reviewer"] = [{"id": effective_reviewer}]
            for start in range(0, len(record_ids), 200):
                client.batch_update(
                    queue_spec,
                    record_ids[start : start + 200],
                    queue_patch,
                )

        approved = counts_for_batch(local_queue_paths, "approved")
        rejected = counts_for_batch(local_queue_paths, "rejected")
        needs_revision = counts_for_batch(local_queue_paths, "needs_revision")
        total = len(batch["objects"])
        status = (
            "completed" if approved + rejected + needs_revision == total else "running"
        )
        patch: dict[str, Any] = {
            "approved_count": approved,
            "rejected_count": rejected,
            "needs_revision_count": needs_revision,
            "status": status,
        }
        if status == "completed":
            patch["completed_at"] = now_text()
        batch_record_id = str(batch.get("review_batch_record_id", ""))
        if batch_record_id:
            client.record_upsert(batch_spec, patch, batch_record_id)
        for path in iter_notes(VAULT_ROOT / "13_review" / "review_batch"):
            fields, body = read_note(path)
            if fields.get("batch_id") != batch["batch_id"]:
                continue
            fields.update(patch)
            write_note(path, fields, body)
            break
        batch["state"] = "review_completed" if status == "completed" else "reviewing"
        batch["approved_count"] = approved
        batch["rejected_count"] = rejected
        batch["needs_revision_count"] = needs_revision
        batch["last_pull_at"] = pulled_at
        batch["last_pull_result"] = {
            "remote_records": len(remote_rows),
            "approved": counts["approved"] - batch_counts_before["approved"],
            "rejected": counts["rejected"] - batch_counts_before["rejected"],
            "needs_revision": (
                counts["needs_revision"] - batch_counts_before["needs_revision"]
            ),
            "incomplete": counts["incomplete"] - batch_counts_before["incomplete"],
        }

    plan["state"] = (
        "review_completed"
        if all(batch["state"] == "review_completed" for batch in plan["batches"])
        else "reviewing"
    )
    plan["updated_at"] = now_text()
    plan["last_pull_at"] = pulled_at
    plan["last_pull_result"] = {
        "approved": counts["approved"],
        "rejected": counts["rejected"],
        "needs_revision": counts["needs_revision"],
        "incomplete": counts["incomplete"],
        "conflicts": counts["conflicts"],
    }
    write_plan(plan)
    if apply:
        applied = apply_review_decisions(client, plan_id, batches, reviewer_id)
        counts["applied"] = applied["applied"]
        counts["conflicts"] = applied["conflicts"]
    return counts


def compact_review_queue(
    client: ReviewPlatformClient,
    keep_completed_batches: int = 1,
    dry_run: bool = True,
    confirm: bool = False,
    completed_retention_days: int = 0,
    model_run_retention_days: int = 90,
) -> dict[str, int]:
    if keep_completed_batches < 0:
        raise ReviewWorkflowError("keep_completed_batches must be zero or greater")
    if completed_retention_days < 0 or model_run_retention_days < 0:
        raise ReviewWorkflowError("retention days must be zero or greater")
    if not dry_run and not confirm:
        raise ReviewWorkflowError(
            "Remote deletion requires explicit --confirm after reviewing a dry run"
        )

    completed: list[tuple[str, str]] = []
    active_batch_ids: set[str] = set()
    for path in iter_notes(VAULT_ROOT / "13_review" / "review_batch"):
        fields, _ = read_note(path)
        batch_id = str(fields.get("batch_id", ""))
        if not batch_id:
            continue
        if fields.get("status") in {"completed", "cancelled", "archived"}:
            completed.append(
                (
                    str(fields.get("completed_at") or fields.get("started_at") or ""),
                    batch_id,
                )
            )
        else:
            active_batch_ids.add(batch_id)
    completed.sort()
    retained_completed = (
        {batch_id for _completed_at, batch_id in completed[-keep_completed_batches:]}
        if keep_completed_batches
        else set()
    )
    completion_by_batch = {
        batch_id: _parse_timestamp(completed_at) for completed_at, batch_id in completed
    }
    completed_cutoff = datetime.now() - timedelta(days=completed_retention_days)
    retained_completed.update(
        batch_id
        for _completed_at, batch_id in completed
        if completion_by_batch.get(batch_id)
        and completion_by_batch[batch_id] > completed_cutoff
    )

    local_queues: dict[str, dict[str, Any]] = {}
    local_queue_paths: dict[str, Path] = {}
    for path in iter_notes(VAULT_ROOT / "13_review" / "review_queue"):
        fields, _ = read_note(path)
        queue_id = str(fields.get("queue_id", ""))
        if queue_id:
            local_queues[queue_id] = fields
            local_queue_paths[queue_id] = path

    queue_spec = REVIEW_TABLES["review_queue"]
    remote_rows = client.record_list(
        queue_spec,
        ["queue_id", "batch_id", "review_status"],
    )
    candidates: list[tuple[str, str]] = []
    protected = 0
    unarchived = 0
    for row in remote_rows:
        fields = row.get("fields", row)
        queue_id = str(unwrap_cell(fields.get("queue_id", "")))
        batch_id = str(unwrap_cell(fields.get("batch_id", "")))
        decision = str(unwrap_cell(fields.get("review_status", "")))
        if (
            batch_id in active_batch_ids
            or batch_id in retained_completed
            or decision not in ALL_DECISIONS
        ):
            protected += 1
            continue
        local = local_queues.get(queue_id)
        if (
            not local
            or not local.get("applied_decision")
            or not local.get("history_event_id")
        ):
            unarchived += 1
            continue
        object_type = str(local.get("object_type", ""))
        object_id = str(local.get("object_id", ""))
        history_path = _review_history_path(object_type, object_id)
        latest_path = _latest_review_path(object_type, object_id)
        if not history_path.exists() or not latest_path.exists():
            unarchived += 1
            continue
        record_id = str(row.get("record_id", ""))
        if record_id:
            candidates.append((record_id, queue_id))

    deleted = 0
    if not dry_run:
        for start in range(0, len(candidates), 200):
            chunk = candidates[start : start + 200]
            client.record_delete(
                queue_spec, [record_id for record_id, _queue_id in chunk]
            )
            deleted_at = now_text()
            for record_id, queue_id in chunk:
                local = local_queues.get(queue_id)
                path = local_queue_paths.get(queue_id)
                if not local or not path:
                    continue
                fields, body = read_note(path)
                fields["remote_deleted_record_id"] = record_id
                fields["remote_deleted_at"] = deleted_at
                fields["feishu_record_id"] = ""
                fields["review_sync_status"] = "remote_deleted"
                write_note(path, fields, body)
            deleted += len(chunk)
    candidate_record_ids = {record_id for record_id, _queue_id in candidates}
    batches_with_remaining_remote_queue: set[str] = set()
    for row in remote_rows:
        fields = row.get("fields", row)
        batch_id = str(unwrap_cell(fields.get("batch_id", "")))
        record_id = str(row.get("record_id", ""))
        if batch_id and (not record_id or record_id not in candidate_record_ids):
            batches_with_remaining_remote_queue.add(batch_id)
    eligible_batch_ids = (
        {batch_id for _completed_at, batch_id in completed} - retained_completed
    ) - batches_with_remaining_remote_queue
    batch_candidates: list[tuple[str, str]] = []
    for row in client.record_list(
        REVIEW_TABLES["review_batch"],
        ["batch_id", "status"],
    ):
        fields = row.get("fields", row)
        batch_id = str(unwrap_cell(fields.get("batch_id", "")))
        status = str(unwrap_cell(fields.get("status", "")))
        record_id = str(row.get("record_id", ""))
        if (
            batch_id in eligible_batch_ids
            and status in {"completed", "cancelled"}
            and record_id
        ):
            batch_candidates.append((record_id, batch_id))
    model_candidates: list[tuple[str, str]] = []
    for row in client.record_list(
        REVIEW_TABLES["model_run"],
        ["run_id", "batch_id", "status"],
    ):
        fields = row.get("fields", row)
        run_id = str(unwrap_cell(fields.get("run_id", "")))
        batch_id = str(unwrap_cell(fields.get("batch_id", "")))
        record_id = str(row.get("record_id", ""))
        completed_at = completion_by_batch.get(batch_id)
        model_cutoff = datetime.now() - timedelta(days=model_run_retention_days)
        if (
            run_id
            and batch_id in eligible_batch_ids
            and completed_at
            and completed_at <= model_cutoff
            and record_id
        ):
            model_candidates.append((record_id, batch_id))
    deleted_batches = 0
    deleted_model_runs = 0
    if not dry_run:
        for spec, rows in (
            (REVIEW_TABLES["review_batch"], batch_candidates),
            (REVIEW_TABLES["model_run"], model_candidates),
        ):
            for start in range(0, len(rows), 200):
                chunk = rows[start : start + 200]
                client.record_delete(
                    spec, [record_id for record_id, _batch_id in chunk]
                )
        deleted_at = now_text()
        for directory, id_field, rows in (
            ("13_review/review_batch", "batch_id", batch_candidates),
            ("15_model_run", "batch_id", model_candidates),
        ):
            record_by_batch = {batch_id: record_id for record_id, batch_id in rows}
            for path in iter_notes(VAULT_ROOT / directory):
                fields, body = read_note(path)
                batch_id = str(fields.get(id_field, ""))
                if batch_id not in record_by_batch:
                    continue
                fields["remote_deleted_record_id"] = record_by_batch[batch_id]
                fields["remote_deleted_at"] = deleted_at
                fields["feishu_record_id"] = ""
                fields["status"] = "archived"
                fields["archived_at"] = deleted_at
                write_note(path, fields, body)
        deleted_batches = len(batch_candidates)
        deleted_model_runs = len(model_candidates)
    return {
        "remote_rows": len(remote_rows),
        "protected": protected,
        "unarchived": unarchived,
        "candidates": len(candidates),
        "deleted": deleted,
        "batch_candidates": len(batch_candidates),
        "model_run_candidates": len(model_candidates),
        "deleted_batches": deleted_batches,
        "deleted_model_runs": deleted_model_runs,
    }


def counts_for_batch(paths: Iterable[Path], decision: str) -> int:
    total = 0
    for path in paths:
        fields, _ = read_note(path)
        if (
            fields.get("human_decision") == decision
            and str(fields.get("review_comments", "")).strip()
        ):
            total += 1
    return total


def _find_entity_by_id(entity_id: str) -> Path | None:
    for path in iter_notes(VAULT_ROOT / "07_entity"):
        fields, _ = read_note(path)
        if (
            fields.get("type") == "entity"
            and str(fields.get("entity_id", "")) == entity_id
        ):
            return path
    return None


def _find_note_by_stem(directory: str, stem: str) -> Path | None:
    matches = list((VAULT_ROOT / directory).rglob(f"{stem}.md"))
    return matches[0] if matches else None


def _b11_snapshot_paths() -> list[Path]:
    paths = [
        path
        for directory in (
            "06_element",
            "07_entity",
            "10_relation",
            "12_package_manifest",
        )
        for path in iter_notes(VAULT_ROOT / directory)
    ]
    aliases = CONTROL_ROOT / "id_registry" / "aliases.json"
    paths.append(aliases)
    return paths


def _delivery_status_from_comments(comments: str) -> str:
    token = re.split(r"[\s:：|,，;；]+", comments.strip(), maxsplit=1)[0]
    return token if token in {"pending", "in_progress", "completed"} else ""


def _save_id_aliases(aliases: dict[str, str]) -> None:
    path = CONTROL_ROOT / "id_registry" / "aliases.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "schema": "gigahistoria.local_id_aliases",
        "version": 1,
        "aliases": {},
    }
    if path.exists():
        payload = json.loads(path.read_text(encoding="utf-8"))
    current = payload.setdefault("aliases", {})
    for old_id, new_id in aliases.items():
        existing = current.get(old_id)
        if existing and existing != new_id:
            raise ReviewWorkflowError(
                f"ID alias conflict for {old_id}: {existing} != {new_id}"
            )
        current[old_id] = new_id
    temp = path.with_suffix(".tmp")
    temp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    replace_with_retry(temp, path)


def _apply_b11_decision(
    client: ReviewPlatformClient,
    queue_fields: dict[str, Any],
    decision: str,
) -> tuple[int, int]:
    if decision != "approved":
        return 1, 0
    try:
        payload = json.loads(str(queue_fields.get("detail_payload", "{}")))
    except json.JSONDecodeError:
        return 0, 1
    survivor_id = str(payload.get("proposed_survivor_id", ""))
    member_ids = [str(value) for value in payload.get("member_entity_ids", [])]
    member_paths = {
        entity_id: _find_entity_by_id(entity_id) for entity_id in member_ids
    }
    survivor_path = member_paths.get(survivor_id)
    if (
        not survivor_path
        or survivor_id not in member_ids
        or any(path is None for path in member_paths.values())
    ):
        return 0, 1
    survivor_fields, _ = read_note(survivor_path)

    queue_id = str(queue_fields.get("queue_id", ""))
    absorbed_stems = {
        path.stem
        for entity_id, path in member_paths.items()
        if entity_id != survivor_id and path is not None
    }
    survivor_stem = survivor_path.stem

    for path in iter_notes(VAULT_ROOT / TYPE_TO_SPEC["relation"].directory):
        fields, _ = read_note(path)
        old_from = link_target(fields.get("from_entity_id"))
        old_to = link_target(fields.get("to_entity_id"))
        new_from = survivor_stem if old_from in absorbed_stems else old_from
        new_to = survivor_stem if old_to in absorbed_stems else old_to
        if old_from != old_to and new_from and new_from == new_to:
            return 0, 1

    survivor_body = read_note(survivor_path)[1]
    survivor_elements = list(
        dict.fromkeys(
            value
            for value in (
                survivor_fields.get("element_ids")
                if isinstance(survivor_fields.get("element_ids"), list)
                else []
            )
            if value
        )
    )
    aliases = [
        value.strip()
        for value in re.split(r"[\n,]+", str(survivor_fields.get("aliases", "")))
        if value.strip()
    ]
    canonical_name = str(survivor_fields.get("canonical_name", ""))
    for absorbed_id in (value for value in member_ids if value != survivor_id):
        absorbed_path = member_paths[absorbed_id]
        assert absorbed_path is not None
        absorbed_fields, _ = read_note(absorbed_path)
        for element_link in (
            absorbed_fields.get("element_ids")
            if isinstance(absorbed_fields.get("element_ids"), list)
            else []
        ):
            if element_link and element_link not in survivor_elements:
                survivor_elements.append(element_link)
        aliases.append(str(absorbed_fields.get("canonical_name", "")).strip())
        aliases.extend(
            value.strip()
            for value in re.split(r"[\n,]+", str(absorbed_fields.get("aliases", "")))
            if value.strip()
        )
    aliases = list(
        dict.fromkeys(value for value in aliases if value and value != canonical_name)
    )
    survivor_fields["aliases"] = ",".join(aliases)
    survivor_fields["element_ids"] = survivor_elements
    try:
        survivor_fields["content_version"] = str(
            int(survivor_fields.get("content_version", "1")) + 1
        )
    except (TypeError, ValueError):
        survivor_fields["content_version"] = str(
            survivor_fields.get("content_version", "1")
        )
    write_note(survivor_path, survivor_fields, survivor_body)

    redirects: dict[str, str] = {}
    for absorbed_id in (value for value in member_ids if value != survivor_id):
        redirects[absorbed_id] = survivor_id
        path = member_paths[absorbed_id]
        assert path is not None
        fields, body = read_note(path)
        marker = f"[B11_REDIRECT={survivor_id};QUEUE={queue_id}]"
        note = str(fields.get("disambiguation_note", ""))
        if marker not in note:
            fields["disambiguation_note"] = f"{marker}\n{note}".strip()
            fields["element_ids"] = []
            try:
                fields["content_version"] = str(
                    int(fields.get("content_version", "1")) + 1
                )
            except (TypeError, ValueError):
                fields["content_version"] = str(fields.get("content_version", "1"))
            write_note(path, fields, body)
    _save_id_aliases(redirects)

    survivor_link = f"[[{survivor_path.stem}]]"
    for object_type, link_fields in (
        ("element", ("entity_id",)),
        ("relation", ("from_entity_id", "to_entity_id")),
    ):
        spec = TYPE_TO_SPEC[object_type]
        for path in iter_notes(VAULT_ROOT / spec.directory):
            fields, body = read_note(path)
            changed_fields: list[str] = []
            for name in link_fields:
                if link_target(fields.get(name)) in absorbed_stems:
                    fields[name] = survivor_link
                    changed_fields.append(name)
            if not changed_fields:
                continue
            write_note(path, fields, body)

    absorbed_ids = set(member_ids) - {survivor_id}
    package_spec = TYPE_TO_SPEC["package_manifest"]
    for path in iter_notes(VAULT_ROOT / package_spec.directory):
        fields, body = read_note(path)
        if fields.get("status") not in {"draft", "generating", "reviewing"}:
            continue
        entity_ids = [
            value.strip()
            for value in re.split(r"[\n,]+", str(fields.get("entity_ids", "")))
            if value.strip()
        ]
        if not absorbed_ids.intersection(entity_ids):
            continue
        normalized = []
        for entity_id in entity_ids:
            replacement = survivor_id if entity_id in absorbed_ids else entity_id
            if replacement not in normalized:
                normalized.append(replacement)
        fields["entity_ids"] = ",".join(normalized)
        try:
            fields["content_version"] = str(int(fields.get("content_version", "1")) + 1)
        except (TypeError, ValueError):
            fields["content_version"] = str(fields.get("content_version", "1"))
        write_note(path, fields, body)
    return 1, 0


def apply_review_decisions(
    client: ReviewPlatformClient,
    plan_id: str,
    batches: str | None = None,
    reviewer_id: str | None = None,
) -> dict[str, int]:
    plan = read_plan(plan_id)
    chosen = _batch_selector(batches, len(plan["batches"]))
    counts = {"applied": 0, "conflicts": 0, "skipped": 0}
    pending_local: list[tuple[Path, Path, str]] = []
    operation_applied_at = now_text()
    remote_apply_updates: dict[tuple[str, str], list[str]] = defaultdict(list)

    def mark_apply_state(
        queue_fields: dict[str, Any],
        status: str,
        applied_at: str = "",
    ) -> None:
        queue_fields["local_apply_status"] = status
        if applied_at:
            queue_fields["applied_at"] = applied_at
        record_id = str(queue_fields.get("feishu_record_id") or "")
        if record_id:
            remote_apply_updates[(status, applied_at)].append(record_id)

    for batch in plan["batches"]:
        if batch["index"] not in chosen:
            continue
        queue_root = (
            VAULT_ROOT
            / "13_review"
            / "review_queue"
            / plan["selection"]["stage"]
            / batch["batch_id"]
        )
        for queue_path in iter_notes(queue_root):
            queue_fields, queue_body = read_note(queue_path)
            if reviewer_id:
                queue_fields["reviewer"] = reviewer_id
                write_note(queue_path, queue_fields, queue_body)
            decision = str(queue_fields.get("human_decision", ""))
            comments = str(queue_fields.get("review_comments", "")).strip()
            if decision not in ALL_DECISIONS or not comments:
                counts["skipped"] += 1
                continue
            if queue_fields.get("applied_decision") == decision:
                mark_apply_state(
                    queue_fields,
                    "applied",
                    str(queue_fields.get("applied_at") or operation_applied_at),
                )
                write_note(queue_path, queue_fields, queue_body)
                counts["skipped"] += 1
                continue
            if plan["selection"]["stage"] == "B11_cross_chapter_merge":
                event_seed = "|".join(
                    (
                        str(queue_fields.get("queue_id", "")),
                        decision,
                        comments,
                        str(queue_fields.get("content_hash", "")),
                    )
                )
                event_id = f"REV_{sha256_text(event_seed)[:20].upper()}"
                snapshot_path = CONTROL_ROOT / "transactions" / f"{event_id}.json"
                snapshot_files(VAULT_ROOT, _b11_snapshot_paths(), snapshot_path)
                try:
                    applied, conflicts = _apply_b11_decision(
                        client, queue_fields, decision
                    )
                except Exception:
                    restore_snapshot(VAULT_ROOT, snapshot_path)
                    raise
                counts["applied"] += applied
                counts["conflicts"] += conflicts
                if applied:
                    applied_at = operation_applied_at
                    event = {
                        "review_event_id": event_id,
                        "object_type": "entity",
                        "object_id": str(queue_fields.get("object_id", "")),
                        "source_path": "",
                        "pipeline_stage": plan["selection"]["stage"],
                        "plan_id": plan_id,
                        "batch_id": queue_fields.get("batch_id", ""),
                        "queue_id": queue_fields.get("queue_id", ""),
                        "review_round": queue_fields.get("review_round", 1),
                        "human_decision": decision,
                        "review_comments": comments,
                        "content_hash": queue_fields.get("content_hash", ""),
                        "content_snapshot": queue_fields.get("detail_payload", ""),
                        "transaction_snapshot": snapshot_path.relative_to(
                            VAULT_ROOT
                        ).as_posix(),
                        "applied_at": applied_at,
                    }
                    _save_review_event(event)
                    queue_fields["applied_decision"] = decision
                    queue_fields["history_event_id"] = event["review_event_id"]
                    mark_apply_state(queue_fields, "applied", applied_at)
                    write_note(queue_path, queue_fields, queue_body)
                elif conflicts:
                    queue_fields["review_sync_status"] = "conflict"
                    mark_apply_state(queue_fields, "conflict")
                    write_note(queue_path, queue_fields, queue_body)
                continue

            object_path = VAULT_ROOT / str(queue_fields.get("source_path", ""))
            if not object_path.exists():
                queue_fields["review_sync_status"] = "conflict"
                mark_apply_state(queue_fields, "conflict")
                write_note(queue_path, queue_fields, queue_body)
                counts["conflicts"] += 1
                continue
            object_fields, object_body = read_note(object_path)
            current_hash = content_hash(
                object_fields,
                object_body,
                _review_hash_ignored(plan["selection"]["stage"]),
            )
            if current_hash != str(queue_fields.get("content_hash", "")):
                queue_fields["review_sync_status"] = "conflict"
                mark_apply_state(queue_fields, "conflict")
                write_note(queue_path, queue_fields, queue_body)
                counts["conflicts"] += 1
                continue
            object_type = str(queue_fields.get("object_type", ""))
            spec = TYPE_TO_SPEC.get(object_type)
            if not spec:
                queue_fields["review_sync_status"] = "conflict"
                mark_apply_state(queue_fields, "conflict")
                write_note(queue_path, queue_fields, queue_body)
                counts["conflicts"] += 1
                continue
            pending_local.append((queue_path, object_path, decision))

    for queue_path, object_path, decision in pending_local:
        object_fields, object_body = read_note(object_path)
        queue_fields, queue_body = read_note(queue_path)
        before_status = str(object_fields.get("review_status", ""))
        before_version = str(object_fields.get("content_version", "1"))
        object_type = str(
            queue_fields.get("object_type", object_fields.get("type", ""))
        )
        object_id = str(
            queue_fields.get("object_id")
            or object_fields.get(TYPE_TO_SPEC[object_type].id_field)
            or object_path.stem
        )
        comments = str(queue_fields.get("review_comments", "")).strip()
        event_seed = "|".join(
            (
                str(queue_fields.get("queue_id", "")),
                decision,
                comments,
                str(queue_fields.get("content_hash", "")),
            )
        )
        event_id = f"REV_{sha256_text(event_seed)[:20].upper()}"
        affected_paths = [object_path]
        corpus_path: Path | None = None
        previous_assessment_path: Path | None = None
        if object_type == "confidence_assessment" and decision == "approved":
            corpus_stem = link_target(object_fields.get("corpus_segment_id"))
            corpus_path = _find_note_by_stem("05_corpus_segment", corpus_stem)
            if corpus_path:
                affected_paths.append(corpus_path)
                corpus_fields, _corpus_body = read_note(corpus_path)
                previous_stem = link_target(corpus_fields.get("active_assessment_id"))
                if previous_stem and previous_stem != object_path.stem:
                    previous_assessment_path = _find_note_by_stem(
                        "09_confidence_assessment",
                        previous_stem,
                    )
                    if previous_assessment_path:
                        affected_paths.append(previous_assessment_path)
            assessment_changed = str(
                object_fields.get("adjustment_reason", "")
            ) != comments or not bool(object_fields.get("is_current"))
            object_fields["adjustment_reason"] = comments
            if assessment_changed:
                _bump_content_version(object_fields)
        if object_type == "package_manifest":
            delivery_status = _delivery_status_from_comments(comments)
            if decision == "approved" and not delivery_status:
                queue_fields["review_sync_status"] = "conflict"
                mark_apply_state(queue_fields, "conflict")
                write_note(queue_path, queue_fields, queue_body)
                counts["conflicts"] += 1
                continue
            if delivery_status:
                object_fields["client_delivery_status"] = delivery_status
                object_fields["status"] = (
                    "delivered"
                    if decision == "approved" and delivery_status == "completed"
                    else "reviewing"
                )
        affected_paths.extend(
            [
                queue_path,
                _review_history_path(object_type, object_id),
                _latest_review_path(object_type, object_id),
            ]
        )
        with _local_transaction(event_id, affected_paths) as snapshot_path:
            _set_stage_status(object_fields, plan["selection"]["stage"], decision)
            if object_type == "confidence_assessment" and decision == "approved":
                object_fields["is_current"] = True
            write_note(object_path, object_fields, object_body)
            if previous_assessment_path:
                previous_fields, previous_body = read_note(previous_assessment_path)
                if previous_fields.get("is_current"):
                    previous_fields["is_current"] = False
                    _bump_content_version(previous_fields)
                    write_note(
                        previous_assessment_path,
                        previous_fields,
                        previous_body,
                    )
            if corpus_path and decision == "approved":
                corpus_fields, corpus_body = read_note(corpus_path)
                active_assessment_id = note_link(object_path)
                final_confidence = object_fields.get(
                    "final_confidence",
                    corpus_fields.get("final_confidence", ""),
                )
                if (
                    corpus_fields.get("active_assessment_id") != active_assessment_id
                    or corpus_fields.get("final_confidence") != final_confidence
                ):
                    corpus_fields["active_assessment_id"] = active_assessment_id
                    corpus_fields["final_confidence"] = final_confidence
                    _bump_content_version(corpus_fields)
                    write_note(corpus_path, corpus_fields, corpus_body)
            applied_at = operation_applied_at
            event = {
                "review_event_id": event_id,
                "object_type": object_type,
                "object_id": object_id,
                "source_path": object_path.relative_to(VAULT_ROOT).as_posix(),
                "pipeline_stage": plan["selection"]["stage"],
                "chapter_id": str(
                    queue_fields.get("chapter_id")
                    or link_target(object_fields.get("chapter_id"))
                    or ""
                ),
                "plan_id": plan_id,
                "batch_id": queue_fields.get("batch_id", ""),
                "queue_id": queue_fields.get("queue_id", ""),
                "review_round": queue_fields.get("review_round", 1),
                "human_decision": decision,
                "review_comments": queue_fields.get("review_comments", ""),
                "reviewer": queue_fields.get("reviewer", ""),
                "content_hash": queue_fields.get("content_hash", ""),
                "content_snapshot": queue_fields.get("detail_payload", ""),
                "transaction_snapshot": snapshot_path.relative_to(
                    VAULT_ROOT
                ).as_posix(),
                "before_review_status": before_status,
                "after_review_status": decision,
                "before_content_version": before_version,
                "after_content_version": str(object_fields.get("content_version", "1")),
                "reviewed_at": queue_fields.get("reviewed_at", ""),
                "decision_pulled_at": queue_fields.get(
                    "decision_pulled_at",
                    "",
                ),
                "applied_at": applied_at,
            }
            _save_review_event(event)
            queue_fields["applied_decision"] = decision
            queue_fields["applied_content_hash"] = content_hash(
                object_fields,
                object_body,
                _stage_gate_hash_ignored(plan["selection"]["stage"]),
            )
            queue_fields["history_event_id"] = event["review_event_id"]
            queue_fields["review_sync_status"] = "applied"
            mark_apply_state(queue_fields, "applied", applied_at)
            write_note(queue_path, queue_fields, queue_body)
        counts["applied"] += 1

    queue_spec = REVIEW_TABLES["review_queue"]
    for (status, applied_at), record_ids in remote_apply_updates.items():
        patch: dict[str, Any] = {"local_apply_status": status}
        if applied_at:
            patch["applied_at"] = applied_at
        for start in range(0, len(record_ids), 200):
            client.batch_update(
                queue_spec,
                record_ids[start : start + 200],
                patch,
            )

    for batch in plan["batches"]:
        if batch["index"] not in chosen:
            continue
        queue_root = (
            VAULT_ROOT
            / "13_review"
            / "review_queue"
            / plan["selection"]["stage"]
            / batch["batch_id"]
        )
        queue_rows = [read_note(path)[0] for path in iter_notes(queue_root)]
        if queue_rows and all(row.get("applied_decision") for row in queue_rows):
            batch["state"] = "applied"
    if all(batch.get("state") == "applied" for batch in plan["batches"]):
        plan["state"] = "applied"
    plan["updated_at"] = now_text()
    write_plan(plan)
    _write_completed_stage_gates(plan)
    return counts


def _find_queue_path(queue_id: str) -> Path:
    for path in iter_notes(VAULT_ROOT / "13_review" / "review_queue"):
        fields, _ = read_note(path)
        if fields.get("queue_id") == queue_id:
            return path
    raise ReviewWorkflowError(f"ReviewQueue not found: {queue_id}")


REVISION_PROTECTED_FIELDS = {
    "type",
    "review_status",
    "stage_review_statuses",
    "content_version",
    "feishu_record_id",
    "last_sync",
    "sync_content_hash",
    "review_queue_record_id",
    "review_queue_hash",
    "review_comments",
    "human_decision",
}


def editable_revision_content(queue_id: str) -> dict[str, Any]:
    queue_path = _find_queue_path(queue_id)
    queue_fields, _queue_body = read_note(queue_path)
    object_path = VAULT_ROOT / str(queue_fields.get("source_path", ""))
    if not object_path.exists():
        raise ReviewWorkflowError(f"Reviewed object no longer exists: {object_path}")
    fields, body = read_note(object_path)
    object_type = str(fields.get("type", ""))
    spec = TYPE_TO_SPEC.get(object_type)
    protected = set(REVISION_PROTECTED_FIELDS)
    if spec:
        protected.add(spec.id_field)
    return {
        "object_path": object_path.relative_to(VAULT_ROOT).as_posix(),
        "editable_fields": {
            key: value for key, value in fields.items() if key not in protected
        },
        "body": body,
    }


def revise_review_queue(
    queue_id: str,
    revision_note: str,
    field_updates: dict[str, Any] | None = None,
    revised_body: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    queue_path = _find_queue_path(queue_id)
    queue_fields, queue_body = read_note(queue_path)
    if queue_fields.get("applied_decision") != "needs_revision":
        raise ReviewWorkflowError("Only an applied needs_revision queue can be revised")
    object_path = VAULT_ROOT / str(queue_fields.get("source_path", ""))
    if not object_path.exists():
        raise ReviewWorkflowError(f"Reviewed object no longer exists: {object_path}")
    fields, body = read_note(object_path)
    object_type = str(fields.get("type", ""))
    spec = TYPE_TO_SPEC.get(object_type)
    protected = set(REVISION_PROTECTED_FIELDS)
    if spec:
        protected.add(spec.id_field)
    updates = field_updates or {}
    unknown = sorted(set(updates) - set(fields))
    forbidden = sorted(set(updates) & protected)
    if unknown:
        raise ReviewWorkflowError(
            "Revision contains unknown fields: " + ", ".join(unknown)
        )
    if forbidden:
        raise ReviewWorkflowError(
            "Revision cannot modify protected fields: " + ", ".join(forbidden)
        )
    revised_fields = dict(fields)
    revised_fields.update(updates)
    next_body = body if revised_body is None else revised_body
    stage = str(queue_fields.get("pipeline_stage", ""))
    comparison_ignored = _review_hash_ignored(stage) | {"content_version"}
    before_hash = content_hash(fields, body, comparison_ignored)
    after_hash = content_hash(revised_fields, next_body, comparison_ignored)
    if before_hash == after_hash:
        raise ReviewWorkflowError(
            "Revision must change at least one business field or the object body"
        )
    event_id = (
        "REVISION_"
        + sha256_text(f"{queue_id}|{revision_note}|{before_hash}|{after_hash}")[
            :20
        ].upper()
    )
    if not dry_run:
        with _local_transaction(event_id, [object_path, queue_path]):
            _set_stage_status(revised_fields, stage, "revised")
            _bump_content_version(revised_fields)
            write_note(object_path, revised_fields, next_body)
            queue_fields["revision_note"] = revision_note
            queue_fields["review_sync_status"] = "revised"
            queue_fields["revision_before_hash"] = before_hash
            queue_fields["revision_after_hash"] = after_hash
            write_note(queue_path, queue_fields, queue_body)
    return {
        "queue_id": queue_id,
        "object_path": object_path.relative_to(VAULT_ROOT).as_posix(),
        "event_id": event_id,
        "changed_fields": sorted(
            key for key, value in updates.items() if fields.get(key) != value
        ),
        "body_changed": body != next_body,
        "before_hash": before_hash,
        "after_hash": after_hash,
        "dry_run": dry_run,
    }


def resubmit_review_queue(queue_id: str) -> dict[str, Any]:
    queue_path = _find_queue_path(queue_id)
    queue_fields, _ = read_note(queue_path)
    object_path = VAULT_ROOT / str(queue_fields.get("source_path", ""))
    fields, _ = read_note(object_path)
    stage = str(queue_fields.get("pipeline_stage", ""))
    if _stage_status(fields, stage) != "revised":
        raise ReviewWorkflowError("Object must be revised before resubmission")
    plan = create_review_plan(
        stage,
        str(queue_fields.get("source_name") or queue_fields.get("source_id") or "")
        or None,
        str(queue_fields.get("chapter_title") or queue_fields.get("chapter_id") or "")
        or None,
        1,
        ("revised",),
    )
    selected = [
        row
        for batch in plan["batches"]
        for row in batch["objects"]
        if row["object_id"] == queue_fields.get("object_id")
    ]
    if not selected:
        raise ReviewWorkflowError("Revised object was not selected for resubmission")
    batch = plan["batches"][0]
    batch["objects"] = [selected[0]]
    batch["chapter_id"] = selected[0]["chapter_id"] or "GLOBAL"
    batch["depends_on_batch_id"] = []
    plan["batches"] = [batch]
    plan["object_count"] = 1
    write_plan(plan)
    return plan


def cancel_review_plan(
    client: ReviewPlatformClient | None,
    plan_id: str,
    dry_run: bool = False,
    confirm: bool = False,
) -> dict[str, int]:
    if not dry_run and not confirm:
        raise ReviewWorkflowError(
            "Run cancel with --dry-run first, then use --confirm."
        )
    plan = read_plan(plan_id)
    selected_batches = [
        batch
        for batch in plan["batches"]
        if batch.get("state") not in {"applied", "cancelled"}
    ]
    batch_notes: list[tuple[Path, dict[str, Any], str]] = []
    queue_notes: list[tuple[Path, dict[str, Any], str, Path | None]] = []
    remote_queue_record_ids: list[str] = []
    wanted_batch_ids = {batch["batch_id"] for batch in selected_batches}
    for path in iter_notes(VAULT_ROOT / "13_review" / "review_batch"):
        fields, body = read_note(path)
        if fields.get("batch_id") in wanted_batch_ids:
            batch_notes.append((path, fields, body))
    for batch in selected_batches:
        queue_root = (
            VAULT_ROOT
            / "13_review"
            / "review_queue"
            / plan["selection"]["stage"]
            / batch["batch_id"]
        )
        for queue_path in iter_notes(queue_root):
            queue_fields, queue_body = read_note(queue_path)
            if queue_fields.get("applied_decision"):
                continue
            record_id = str(queue_fields.get("feishu_record_id", ""))
            if record_id:
                remote_queue_record_ids.append(record_id)
            source_path = str(queue_fields.get("source_path", ""))
            object_path = VAULT_ROOT / source_path if source_path else None
            queue_notes.append((queue_path, queue_fields, queue_body, object_path))
    if dry_run:
        return {
            "cancelled_batches": len(selected_batches),
            "remote_queue_deletions": len(remote_queue_record_ids),
        }

    if client:
        for batch in selected_batches:
            record_id = str(batch.get("review_batch_record_id", ""))
            if record_id:
                client.record_upsert(
                    REVIEW_TABLES["review_batch"],
                    {"status": "cancelled"},
                    record_id,
                )
        for start in range(0, len(remote_queue_record_ids), 200):
            client.record_delete(
                REVIEW_TABLES["review_queue"],
                remote_queue_record_ids[start : start + 200],
            )

    affected_paths = [path for path, _fields, _body in batch_notes]
    affected_paths.extend(path for path, _fields, _body, _object in queue_notes)
    affected_paths.extend(
        object_path
        for _path, _fields, _body, object_path in queue_notes
        if object_path and object_path.exists()
    )
    plan_path = review_plan_path(plan_id)
    affected_paths.append(plan_path)
    event_id = "CANCEL_" + sha256_text(f"{plan_id}|{now_text()}")[:20].upper()
    snapshot_path = CONTROL_ROOT / "transactions" / f"{event_id}.json"
    snapshot_files(VAULT_ROOT, affected_paths, snapshot_path)
    try:
        cancelled_at = now_text()
        for batch in selected_batches:
            batch["state"] = "cancelled"
        for path, fields, body in batch_notes:
            fields["status"] = "cancelled"
            fields["completed_at"] = cancelled_at
            write_note(path, fields, body)
        for queue_path, queue_fields, queue_body, object_path in queue_notes:
            if object_path and object_path.exists():
                object_fields, object_body = read_note(object_path)
                previous = str(
                    queue_fields.get("object_previous_review_status", "draft_ai")
                )
                _set_stage_status(
                    object_fields,
                    plan["selection"]["stage"],
                    previous,
                )
                write_note(object_path, object_fields, object_body)
            remote_record_id = str(queue_fields.get("feishu_record_id", ""))
            queue_fields["review_sync_status"] = "cancelled"
            queue_fields["remote_deleted_record_id"] = remote_record_id
            queue_fields["remote_deleted_at"] = cancelled_at if remote_record_id else ""
            queue_fields["feishu_record_id"] = ""
            write_note(queue_path, queue_fields, queue_body)
        plan["state"] = "cancelled"
        plan["updated_at"] = cancelled_at
        write_plan(plan)
        atomic_write_json(
            CONTROL_ROOT / "review_history" / "cancellations" / f"{plan_id}.json",
            {
                "schema": "gigahistoria.review_plan_cancellation",
                "plan_id": plan_id,
                "cancelled_at": cancelled_at,
                "cancelled_batches": len(selected_batches),
                "deleted_remote_queues": len(remote_queue_record_ids),
                "cancelled_queues": [
                    {
                        "queue_id": str(fields.get("queue_id", "")),
                        "batch_id": str(fields.get("batch_id", "")),
                        "object_type": str(fields.get("object_type", "")),
                        "object_id": str(fields.get("object_id", "")),
                        "source_path": str(fields.get("source_path", "")),
                    }
                    for _path, fields, _body, _object_path in queue_notes
                ],
                "transaction_snapshot": snapshot_path.relative_to(
                    VAULT_ROOT
                ).as_posix(),
            },
        )
        for queue_path, _fields, _body, _object_path in queue_notes:
            queue_path.unlink(missing_ok=True)
    except Exception:
        restore_snapshot(VAULT_ROOT, snapshot_path)
        raise
    return {
        "cancelled_batches": len(selected_batches),
        "remote_queue_deletions": len(remote_queue_record_ids),
    }


def archive_review_plan(plan_id: str, dry_run: bool = False) -> dict[str, int]:
    plan = read_plan(plan_id)
    if plan.get("state") not in {"applied", "cancelled"}:
        raise ReviewWorkflowError(
            "Only applied or cancelled plans can be archived; apply pulled review decisions first"
        )
    if not dry_run:
        plan["archived_from_state"] = plan["state"]
        plan["state"] = "archived"
        plan["archived_at"] = now_text()
        plan["updated_at"] = plan["archived_at"]
        write_plan(plan)
    return {"archived_plans": 1}


def trial_approve_review_plan(
    client: ReviewPlatformClient | None,
    plan_id: str,
    batches: str | None = None,
    reviewer_id: str | None = None,
    dry_run: bool = False,
    confirm_trial: bool = False,
) -> dict[str, int]:
    """Fill human fields with an explicit trial placeholder."""
    if not dry_run and not confirm_trial:
        raise ReviewWorkflowError(
            "Trial approval requires --confirm-trial; it is not a real human decision."
        )
    plan = read_plan(plan_id)
    chosen = _batch_selector(batches, len(plan["batches"]))
    record_ids: list[str] = []
    for batch in plan["batches"]:
        if int(batch["index"]) not in chosen:
            continue
        root = (
            VAULT_ROOT
            / "13_review"
            / "review_queue"
            / str(plan["selection"]["stage"])
            / str(batch["batch_id"])
        )
        for path in iter_notes(root):
            fields, _body = read_note(path)
            record_id = str(fields.get("feishu_record_id", ""))
            if record_id:
                record_ids.append(record_id)
    comment = "待定（全链试运行占位，非人工审定）"
    if plan["selection"]["stage"] == "P1_package_delivery":
        comment = "completed: 待定（全链试运行占位，非人工审定）"
    if not dry_run:
        if client is None:
            raise ReviewWorkflowError("Trial approval requires a Feishu client")
        patch: dict[str, Any] = {
            "human_decision": "approved",
            "review_comments": comment,
            "review_status": "approved",
            "reviewed_at": now_text(),
        }
        if reviewer_id:
            patch["reviewer"] = [{"id": reviewer_id}]
        queue_spec = TYPE_TO_SPEC["review_queue"]
        for start in range(0, len(record_ids), 200):
            client.batch_update(queue_spec, record_ids[start : start + 200], patch)
    return {
        "selected_batches": len(chosen),
        "placeholder_approved": len(record_ids),
    }


def publish_objects(
    source: str | None = None,
    chapter: str | None = None,
    dry_run: bool = False,
    confirm: bool = False,
) -> dict[str, int]:
    if not dry_run and not confirm:
        raise ReviewWorkflowError(
            "Run publish with --dry-run first, then use --confirm."
        )
    selected_by_path: dict[Path, tuple[dict[str, Any], str]] = {}
    package_count = 0
    for package_path in iter_notes(VAULT_ROOT / "12_package_manifest"):
        package_fields, _package_body = read_note(package_path)
        if package_fields.get("type") != "package_manifest":
            continue
        if not _matches_scope(_scope(package_path, package_fields), source, chapter):
            continue
        if (
            package_fields.get("review_status") != "approved"
            or package_fields.get("client_delivery_status") != "completed"
        ):
            continue
        package_id = str(package_fields.get("package_id") or package_path.stem)
        manifest_path = CONTROL_ROOT / "package_manifests" / f"{package_id}.json"
        if not manifest_path.exists():
            raise ReviewWorkflowError(
                f"Approved package has no immutable local manifest: {package_id}"
            )
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if manifest.get("package_id") != package_id:
            raise ReviewWorkflowError(
                f"Package manifest identity mismatch: {package_id}"
            )
        chapter_id = str(manifest.get("chapter_id", ""))
        require_stage_gate("P1_package_delivery", chapter_id)
        for row in manifest.get("objects", []):
            relative = Path(str(row.get("path", "")))
            object_path = (VAULT_ROOT / relative).resolve()
            try:
                object_path.relative_to(VAULT_ROOT.resolve())
            except ValueError as exc:
                raise ReviewWorkflowError(
                    f"Package manifest path escapes the vault: {relative}"
                ) from exc
            if not object_path.exists():
                raise ReviewWorkflowError(
                    f"Package manifest object is missing: {relative}"
                )
            object_fields, object_body = read_note(object_path)
            if object_fields.get("review_status") not in {"approved", "published"}:
                raise ReviewWorkflowError(f"Package object is not approved: {relative}")
            if (
                object_fields.get("type") == "element"
                and _stage_status(object_fields, "B5_element_bind") != "approved"
            ):
                raise ReviewWorkflowError(
                    f"Package Element binding is not approved: {relative}"
                )
            ignored = set(REVIEW_HASH_IGNORED)
            if object_fields.get("type") == "package_manifest":
                ignored.update({"status", "client_delivery_status"})
            actual_hash = content_hash(object_fields, object_body, ignored)
            if actual_hash != row.get("content_hash"):
                raise ReviewWorkflowError(
                    f"Package object changed after manifest creation: {relative}"
                )
            selected_by_path[object_path] = (object_fields, object_body)
        package_count += 1
    if not package_count:
        raise ReviewWorkflowError(
            "No approved and delivered PackageManifest matches the publish scope"
        )
    selected = [
        (path, fields, body)
        for path, (fields, body) in sorted(
            selected_by_path.items(), key=lambda item: item[0].as_posix()
        )
        if fields.get("review_status") != "published"
    ]
    if not dry_run:
        for path, fields, body in selected:
            event_id = (
                "PUB_"
                + sha256_text(
                    f"{path.relative_to(VAULT_ROOT)}|{content_hash(fields, body)}"
                )[:20].upper()
            )
            snapshot_path = CONTROL_ROOT / "transactions" / f"{event_id}.json"
            snapshot_files(VAULT_ROOT, [path], snapshot_path)
            fields["review_status"] = "published"
            write_note(path, fields, body)
            object_type = str(fields.get("type", ""))
            spec = TYPE_TO_SPEC.get(object_type)
            object_id = str(fields.get(spec.id_field) if spec else "") or path.stem
            _save_review_event(
                {
                    "review_event_id": event_id,
                    "object_type": object_type,
                    "object_id": object_id,
                    "source_path": path.relative_to(VAULT_ROOT).as_posix(),
                    "pipeline_stage": "publish",
                    "human_decision": "published",
                    "transaction_snapshot": snapshot_path.relative_to(
                        VAULT_ROOT
                    ).as_posix(),
                    "applied_at": now_text(),
                }
            )
    return {"publishable": len(selected), "published": 0 if dry_run else len(selected)}


def rollback_review_event(
    event_id: str,
    dry_run: bool = False,
    confirm: bool = False,
) -> dict[str, int]:
    if not dry_run and not confirm:
        raise ReviewWorkflowError(
            "Run rollback with --dry-run first, then use --confirm."
        )
    rollback_path = CONTROL_ROOT / "review_history" / "rollbacks.ndjson"
    if rollback_path.exists():
        for line in rollback_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            if row.get("review_event_id") == event_id:
                raise ReviewWorkflowError(
                    f"Review event already rolled back: {event_id}"
                )
    event: dict[str, Any] | None = None
    for path in (CONTROL_ROOT / "review_history").rglob("*.ndjson"):
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            if row.get("review_event_id") == event_id:
                event = row
                break
        if event:
            break
    if not event:
        raise ReviewWorkflowError(f"Review event not found: {event_id}")
    snapshot_value = str(event.get("transaction_snapshot", ""))
    if not snapshot_value:
        raise ReviewWorkflowError(
            f"Review event has no transaction snapshot: {event_id}"
        )
    stage = str(event.get("pipeline_stage", ""))
    chapter_ids: set[str] = set()
    event_chapter_id = str(event.get("chapter_id", ""))
    if event_chapter_id:
        chapter_ids.add(event_chapter_id)
    source_path = str(event.get("source_path", ""))
    if source_path:
        object_path = VAULT_ROOT / source_path
        if object_path.exists():
            fields, _body = read_note(object_path)
            resolved_chapter = _scope(object_path, fields)["chapter_id"]
            if resolved_chapter:
                chapter_ids.add(resolved_chapter)
    if stage in PIPELINE_STAGES and not chapter_ids:
        stage_root = CONTROL_ROOT / "stage_states"
        if stage_root.exists():
            chapter_ids.update(
                path.name for path in stage_root.iterdir() if path.is_dir()
            )
    snapshot_path = VAULT_ROOT / snapshot_value
    restored = restore_snapshot(VAULT_ROOT, snapshot_path, dry_run)
    invalidated = _invalidate_stage_gates(
        stage,
        chapter_ids,
        event_id,
        dry_run,
    )
    if not dry_run:
        rollback_path.parent.mkdir(parents=True, exist_ok=True)
        with rollback_path.open("a", encoding="utf-8") as handle:
            handle.write(
                json.dumps(
                    {
                        "rollback_id": "RBK_"
                        + sha256_text(event_id + now_text())[:20].upper(),
                        "review_event_id": event_id,
                        "rolled_back_at": now_text(),
                        "restored_files": restored,
                        "invalidated_gates": invalidated,
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                )
                + "\n"
            )
    return {
        "restored_files": restored,
        "invalidated_gates": invalidated,
    }
