"""Structured application services shared by the local UI routes."""

from __future__ import annotations

import contextlib
import io
import json
import re
import tempfile
from collections import Counter
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from assessment_workflow import generate_assessments
from bootstrap_workflow import (
    bootstrap_sources,
    cancel_ingestion_batch,
    get_ingestion_batch,
    list_import_candidates,
    list_ingestion_batches,
)
from corpus_ai_workflow import preview_ai_corpus_split, run_ai_corpus_split
from evidence_workflow import (
    build_snapshot,
    create_scope,
    generate_candidates,
    migrate_snapshot_hash_policy,
    prepare_scope_corpus,
)
from generate_semantic_assets import (
    bind_elements,
    corpus_split_status,
    generate as generate_semantic,
)
from generate_traceability import generate as generate_traceability
from package_workflow import generate_package
from relation_ai_workflow import (
    preview_ai_relations,
    preview_relation_reset,
    relation_status,
    reset_relations,
    run_ai_relations,
)
from review_workflow import (
    apply_review_decisions,
    archive_review_plan,
    cancel_review_plan,
    compact_review_queue,
    create_b11_review_plan,
    create_review_plan,
    dispatch_review_plan,
    editable_revision_content,
    publish_objects,
    read_plan,
    review_dependency_index,
    refresh_reviews,
    resubmit_review_queue,
    revise_review_queue,
    rollback_review_event,
    show_stage_gate,
    validate_stage_gate,
    waive_stage,
)
from settings import (
    CONTROL_ROOT,
    DATA_TABLES,
    EXPECTED_FIELD_NAMES,
    EXPECTED_FIELD_TYPES,
    PIPELINE_STAGES,
    REVIEW_TABLES,
    STAGE_DEPENDENCIES,
    VAULT_ROOT,
    normalize_title_key,
    source_profile,
)
from sync_feishu import LarkError, source_context
from review_platform import create_review_client
from validate_assets import local_check
from vault_io import iter_notes, link_target, read_note, sha256_file, sha256_text


def _source_rows() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for path in iter_notes(VAULT_ROOT / "01_source"):
        fields, _ = read_note(path)
        if fields.get("type") != "source":
            continue
        title = str(fields.get("title") or path.stem)
        profile = source_profile(title)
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


def list_raw_sources() -> list[dict[str, Any]]:
    return list_import_candidates()


def list_import_batches() -> list[dict[str, Any]]:
    return list_ingestion_batches()


def list_chapters(source: str) -> list[dict[str, Any]]:
    source_row = next(
        (
            row
            for row in _source_rows()
            if source
            in {row["source_id"], row["source_stem"], row["title"], row["source_key"]}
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


def _scope_matches(
    path: Path, fields: dict[str, Any], source: str, chapter: str
) -> bool:
    source_id, source_name, chapter_id, chapter_title, _ = source_context(path, fields)
    if source and source not in {source_id, source_name}:
        parts = set(path.relative_to(VAULT_ROOT).parts)
        profile = source_profile(source)
        if str(profile.get("subdir", "")) not in parts:
            return False
    if chapter and (
        chapter != chapter_id
        and normalize_title_key(chapter) != normalize_title_key(chapter_title)
        and chapter not in path.parts
    ):
        return False
    return True


def object_metrics(
    source: str = "", chapter: str = ""
) -> tuple[dict[str, int], dict[str, int]]:
    counts: Counter[str] = Counter()
    status_counts: Counter[str] = Counter()
    scoped_entity_links: set[str] = set()
    for spec in DATA_TABLES.values():
        if spec.record_type == "entity" and (source or chapter):
            continue
        for path in iter_notes(VAULT_ROOT / spec.directory):
            fields, _ = read_note(path)
            if fields.get("type") != spec.record_type:
                continue
            if not _scope_matches(path, fields, source, chapter):
                continue
            counts[spec.record_type] += 1
            status_counts[str(fields.get("review_status") or "unreviewed")] += 1
            if spec.record_type == "element":
                entity_link = link_target(fields.get("entity_id"))
                if entity_link:
                    scoped_entity_links.add(entity_link)
                if link_target(fields.get("corpus_segment_id")):
                    counts["element_bound"] += 1
                else:
                    counts["element_unbound"] += 1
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
        matched_entities = 0
        for path in iter_notes(VAULT_ROOT / "07_entity"):
            fields, _ = read_note(path)
            entity_id = str(fields.get("entity_id") or path.stem)
            if (
                entity_id not in scoped_entity_links
                and path.stem not in scoped_entity_links
            ):
                continue
            matched_entities += 1
            status_counts[str(fields.get("review_status") or "unreviewed")] += 1
        missing_entities = max(0, len(scoped_entity_links) - matched_entities)
        if missing_entities:
            status_counts["unreviewed"] += missing_entities
    return dict(counts), dict(status_counts)


def object_counts(source: str = "", chapter: str = "") -> dict[str, int]:
    return object_metrics(source, chapter)[0]


def _entity_aliases(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    return [item.strip() for item in re.split(r"[,，\n]+", str(value or "")) if item.strip()]


def _entity_governance_data(source: str = "", chapter: str = "") -> dict[str, Any]:
    element_refs: dict[str, list[dict[str, str]]] = {}
    scoped_refs: set[str] = set()
    for path in iter_notes(VAULT_ROOT / "06_element"):
        fields, _ = read_note(path)
        if fields.get("type") != "element":
            continue
        entity_ref = link_target(fields.get("entity_id"))
        if not entity_ref:
            continue
        source_id, source_name, chapter_id, chapter_title, _ = source_context(path, fields)
        item = {
            "element_id": str(fields.get("element_id") or path.stem),
            "element_value": str(fields.get("element_value") or ""),
            "corpus_segment_id": link_target(fields.get("corpus_segment_id")),
            "source": source_name or source_id,
            "chapter": chapter_title or chapter_id,
            "chapter_id": chapter_id,
        }
        element_refs.setdefault(entity_ref, []).append(item)
        if _scope_matches(path, fields, source, chapter):
            scoped_refs.add(entity_ref)

    relation_counts: Counter[str] = Counter()
    for path in iter_notes(VAULT_ROOT / "10_relation"):
        fields, _ = read_note(path)
        if fields.get("type") != "relation":
            continue
        relation_counts[link_target(fields.get("from_entity_id"))] += 1
        relation_counts[link_target(fields.get("to_entity_id"))] += 1

    evidence_counts: Counter[str] = Counter()
    for path in iter_notes(VAULT_ROOT / "08_evidence"):
        fields, _ = read_note(path)
        if fields.get("type") != "evidence":
            continue
        related = fields.get("related_entity_ids") or []
        if not isinstance(related, list):
            related = [related]
        for value in related:
            evidence_counts[link_target(value)] += 1

    all_rows: list[dict[str, Any]] = []
    alias_labels: dict[str, str] = {}
    alias_owners: dict[str, set[str]] = {}
    canonical_owners: dict[str, set[str]] = {}
    for path in iter_notes(VAULT_ROOT / "07_entity"):
        fields, _ = read_note(path)
        if fields.get("type") != "entity":
            continue
        entity_id = str(fields.get("entity_id") or path.stem)
        references = element_refs.get(entity_id) or element_refs.get(path.stem) or []
        aliases = _entity_aliases(fields.get("aliases"))
        row = {
            "entity_id": entity_id,
            "canonical_name": str(fields.get("canonical_name") or ""),
            "entity_type": str(fields.get("entity_type") or ""),
            "aliases": aliases,
            "description": str(fields.get("description") or ""),
            "disambiguation_note": str(fields.get("disambiguation_note") or ""),
            "review_status": str(fields.get("review_status") or "draft_ai"),
            "element_count": len(references),
            "relation_count": sum(relation_counts[key] for key in {entity_id, path.stem}),
            "evidence_count": sum(evidence_counts[key] for key in {entity_id, path.stem}),
            "chapters": sorted({item["chapter"] for item in references if item["chapter"]}),
            "chapter_ids": sorted({item["chapter_id"] for item in references if item["chapter_id"]}),
            "elements": references[:12],
            "path": path.relative_to(VAULT_ROOT).as_posix(),
            "_in_scope": not (source or chapter)
            or entity_id in scoped_refs
            or path.stem in scoped_refs,
        }
        all_rows.append(row)
        canonical_owners.setdefault(normalize_title_key(row["canonical_name"]), set()).add(entity_id)
        for alias in aliases:
            alias_key = normalize_title_key(alias)
            alias_labels.setdefault(alias_key, alias)
            alias_owners.setdefault(alias_key, set()).add(entity_id)

    by_name_type: dict[tuple[str, str], list[dict[str, Any]]] = {}
    by_name: dict[str, list[dict[str, Any]]] = {}
    for row in all_rows:
        name_key = normalize_title_key(row["canonical_name"])
        by_name_type.setdefault((name_key, row["entity_type"]), []).append(row)
        by_name.setdefault(name_key, []).append(row)

    merge_candidates: list[dict[str, Any]] = []
    duplicate_ids: set[str] = set()
    for (name_key, entity_type), members in sorted(by_name_type.items()):
        chapter_ids = sorted({value for row in members for value in row["chapter_ids"]})
        if (
            not name_key
            or len(members) < 2
            or len(chapter_ids) < 2
            or ((source or chapter) and not any(row["_in_scope"] for row in members))
        ):
            continue
        ranked = sorted(
            members,
            key=lambda row: (
                row["review_status"] not in {"approved", "published"},
                -row["element_count"],
                row["entity_id"],
            ),
        )
        member_ids = sorted(row["entity_id"] for row in members)
        candidate_id = "EGC_" + sha256_text("|".join(member_ids))[:16].upper()
        duplicate_ids.update(member_ids)
        merge_candidates.append({
            "candidate_id": candidate_id,
            "canonical_name": ranked[0]["canonical_name"],
            "entity_type": entity_type,
            "member_entity_ids": member_ids,
            "proposed_survivor_id": ranked[0]["entity_id"],
            "member_chapter_ids": chapter_ids,
            "chapters": sorted({value for row in members for value in row["chapters"]}),
            "affected_elements": sum(row["element_count"] for row in members),
            "affected_relations": sum(row["relation_count"] for row in members),
            "affected_evidence": sum(row["evidence_count"] for row in members),
        })

    conflict_groups: list[dict[str, Any]] = []
    conflict_ids: set[str] = set()
    for name_key, members in sorted(by_name.items()):
        types = sorted({row["entity_type"] for row in members})
        if (
            not name_key
            or len(types) < 2
            or ((source or chapter) and not any(row["_in_scope"] for row in members))
        ):
            continue
        member_ids = sorted(row["entity_id"] for row in members)
        conflict_ids.update(member_ids)
        conflict_groups.append({
            "canonical_name": members[0]["canonical_name"],
            "entity_types": types,
            "member_entity_ids": member_ids,
            "chapters": sorted({value for row in members for value in row["chapters"]}),
        })

    rows_by_id = {row["entity_id"]: row for row in all_rows}
    alias_conflict_groups: list[dict[str, Any]] = []
    alias_conflict_ids: set[str] = set()
    for alias_key, owners in sorted(alias_owners.items()):
        member_ids = sorted(owners | canonical_owners.get(alias_key, set()))
        members = [rows_by_id[entity_id] for entity_id in member_ids]
        if (
            not alias_key
            or len(member_ids) < 2
            or ((source or chapter) and not any(row["_in_scope"] for row in members))
        ):
            continue
        alias_conflict_ids.update(member_ids)
        alias_conflict_groups.append({
            "alias": alias_labels.get(alias_key, members[0]["canonical_name"]),
            "member_entity_ids": member_ids,
            "canonical_names": sorted({row["canonical_name"] for row in members}),
            "chapters": sorted({value for row in members for value in row["chapters"]}),
        })

    for row in all_rows:
        if row["entity_id"] in conflict_ids:
            row["governance_status"] = "name_conflict"
        elif row["entity_id"] in duplicate_ids:
            row["governance_status"] = "possible_duplicate"
        elif row["entity_id"] in alias_conflict_ids:
            row["governance_status"] = "alias_conflict"
        elif row["review_status"] not in {"approved", "published"}:
            row["governance_status"] = "needs_review"
        else:
            row["governance_status"] = "stable"

    rows = []
    for row in all_rows:
        if row.pop("_in_scope"):
            rows.append(row)
    return {
        "rows": sorted(rows, key=lambda row: (row["canonical_name"], row["entity_id"])),
        "merge_candidates": merge_candidates,
        "conflict_groups": conflict_groups,
        "alias_conflict_groups": alias_conflict_groups,
    }


def entity_governance(
    source: str = "",
    chapter: str = "",
    query: str = "",
    entity_type: str = "",
    limit: int = 500,
) -> dict[str, Any]:
    data = _entity_governance_data(source, chapter)
    query_key = normalize_title_key(query)
    rows = [
        row for row in data["rows"]
        if (not entity_type or row["entity_type"] == entity_type)
        and (
            not query_key
            or query_key in normalize_title_key(row["canonical_name"])
            or any(query_key in normalize_title_key(alias) for alias in row["aliases"])
            or query_key in normalize_title_key(row["entity_id"])
        )
    ]
    readiness = workflow_readiness(source, chapter)
    plans = [
        row for row in list_review_plans(source, chapter)
        if row.get("stage") == "B6_entity"
    ] + [
        row for row in list_review_plans()
        if row.get("stage") == "B11_cross_chapter_merge"
    ]
    status_counts = Counter(row["governance_status"] for row in data["rows"])
    status_counts["total"] = len(data["rows"])
    return {
        "scope": {"source": source, "chapter": chapter},
        "counts": dict(status_counts),
        "entity_types": sorted({row["entity_type"] for row in data["rows"] if row["entity_type"]}),
        "entities": rows[: max(1, min(limit, 2000))],
        "merge_candidates": data["merge_candidates"],
        "conflict_groups": data["conflict_groups"],
        "alias_conflict_groups": data["alias_conflict_groups"],
        "b6": next((row for row in readiness["stages"] if row["stage"] == "B6_entity"), {}),
        "b11": next((row for row in readiness["stages"] if row["stage"] == "B11_cross_chapter_merge"), {}),
        "plans": plans,
        "merge_events": [
            row for row in list_history(300)
            if row.get("pipeline_stage") == "B11_cross_chapter_merge"
            or row.get("stage") == "B11_cross_chapter_merge"
        ][:50],
    }


def preview_entity_merge_plan(
    source: str = "",
    chapter: str = "",
    batch_size: int = 500,
    candidate_ids: list[str] | None = None,
) -> dict[str, Any]:
    if not 1 <= batch_size <= 500:
        raise ValueError("审核批次必须为 1-500 条")
    data = _entity_governance_data(source, chapter)
    selected_ids = set(candidate_ids or [])
    available_ids = {row["candidate_id"] for row in data["merge_candidates"]}
    candidates = [
        row for row in data["merge_candidates"]
        if not selected_ids or row["candidate_id"] in selected_ids
    ]
    active = [
        row for row in list_review_plans()
        if row.get("stage") == "B11_cross_chapter_merge"
        and row.get("state") not in {"archived", "cancelled"}
    ]
    blockers: list[str] = []
    unknown_ids = sorted(selected_ids - available_ids)
    if unknown_ids:
        blockers.append(f"候选已变化，请刷新后重新选择：{', '.join(unknown_ids)}")
    if not candidates:
        blockers.append("当前范围没有可建立审核计划的跨篇同名同类型候选")
    if active:
        blockers.append(f"已有未归档的 B11 审核计划 {active[0]['plan_id']}")
    for candidate in candidates:
        for chapter_id in candidate["member_chapter_ids"]:
            gate = (show_stage_gate("B10_term", chapter_id) or [None])[0]
            if not gate or gate.get("state") != "completed":
                blockers.append(f"篇章 {chapter_id} 尚未完成 B10")
    blockers = list(dict.fromkeys(blockers))
    return {
        "can_execute": not blockers,
        "object_count": len(candidates),
        "impact_unit": "个跨篇实体归并候选",
        "batch_count": (len(candidates) + batch_size - 1) // batch_size,
        "candidate_ids": [row["candidate_id"] for row in candidates],
        "affected_entities": sum(len(row["member_entity_ids"]) for row in candidates),
        "affected_elements": sum(row["affected_elements"] for row in candidates),
        "affected_relations": sum(row["affected_relations"] for row in candidates),
        "affected_evidence": sum(row["affected_evidence"] for row in candidates),
        "blocking_reasons": blockers,
    }


def execute_entity_merge_plan(
    source: str = "",
    chapter: str = "",
    batch_size: int = 500,
    candidate_ids: list[str] | None = None,
) -> dict[str, Any]:
    preview = preview_entity_merge_plan(source, chapter, batch_size, candidate_ids)
    if not preview["can_execute"]:
        raise ValueError("B11 归并计划未通过预检")
    data = _entity_governance_data(source, chapter)
    selected_ids = set(preview["candidate_ids"])
    candidates = [row for row in data["merge_candidates"] if row["candidate_id"] in selected_ids]
    payload = {
        "schema": "gigahistoria.entity_merge_candidates",
        "schema_version": 1,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "scope": {"source": source, "chapter": chapter},
        "candidates": candidates,
    }
    root = CONTROL_ROOT / "entity_governance" / "candidates"
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"entity-merge-{datetime.now():%Y%m%d-%H%M%S}.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    plan = create_b11_review_plan(path, batch_size)
    return {
        "plan_id": plan["plan_id"],
        "object_count": plan["object_count"],
        "batch_count": len(plan["batches"]),
        "candidate_file": path.relative_to(VAULT_ROOT).as_posix(),
    }


def review_status_counts(source: str = "", chapter: str = "") -> dict[str, int]:
    return object_metrics(source, chapter)[1]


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
        if (
            chapter
            and selected_chapter
            and normalize_title_key(selected_chapter) != normalize_title_key(chapter)
        ):
            continue
        batches = plan.get("batches", [])
        business_state = plan.get("state", "")
        if business_state == "archived":
            business_state = plan.get("archived_from_state", "")
            if not business_state:
                batch_states = {str(batch.get("state", "")) for batch in batches}
                business_state = (
                    next(iter(batch_states)) if len(batch_states) == 1 else "completed"
                )
        rows.append(
            {
                "plan_id": plan.get("plan_id", path.stem),
                "stage": selection.get("stage", ""),
                "object_type": selection.get("object_type", ""),
                "state": plan.get("state", ""),
                "business_state": business_state,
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
                "last_pull_at": plan.get("last_pull_at", ""),
                "last_pull_result": plan.get("last_pull_result", {}),
            }
        )
    return rows


def stage_summary(
    source: str = "",
    chapter: str = "",
    counts: dict[str, int] | None = None,
    readiness: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    plans = list_review_plans(source, chapter)
    counts = counts if counts is not None else object_counts(source, chapter)
    readiness = (
        readiness if readiness is not None else workflow_readiness(source, chapter)
    )
    readiness_by_stage = {
        str(row.get("stage", "")): row for row in readiness.get("stages", [])
    }
    result = []
    for stage, (object_type, layer) in PIPELINE_STAGES.items():
        latest = next((plan for plan in plans if plan["stage"] == stage), None)
        count = counts.get(object_type, 0)
        gate_state = str(readiness_by_stage.get(stage, {}).get("state", ""))
        state = (
            latest["state"]
            if latest
            else gate_state
            if gate_state and gate_state != "not_started"
            else "ready"
            if count
            else "not_started"
        )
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


def workflow_readiness(source: str = "", chapter: str = "") -> dict[str, Any]:
    chapter_rows = list_chapters(source) if source else []
    chapter_row = next(
        (
            row
            for row in chapter_rows
            if normalize_title_key(str(row["title"])) == normalize_title_key(chapter)
        ),
        None,
    )
    chapter_id = str((chapter_row or {}).get("chapter_id", ""))
    plans = list_review_plans(source, chapter)
    dependency_index = review_dependency_index()
    gate_cache: dict[str, dict[str, Any] | None] = {}

    def gate_for(stage: str) -> dict[str, Any] | None:
        if not chapter_id or not stage:
            return None
        if stage not in gate_cache:
            gate_cache[stage] = validate_stage_gate(
                chapter_id,
                stage,
                persist=False,
                dependency_index=dependency_index,
            )
        return gate_cache[stage]

    rows = []
    for stage, (object_type, _layer) in PIPELINE_STAGES.items():
        previous = STAGE_DEPENDENCIES.get(stage, "")
        gate = gate_for(stage)
        previous_gate = gate_for(previous)
        latest = next((plan for plan in plans if plan["stage"] == stage), None)
        state = str(
            (gate or {}).get("state") or (latest or {}).get("state") or "not_started"
        )
        blocker = ""
        ready = bool(source and chapter and chapter_id)
        if not source or not chapter:
            blocker = "请先明确选择史籍和篇章"
            ready = False
        elif not chapter_id:
            blocker = "篇章尚未生成，请先完成基础可追溯层"
            ready = False
        elif previous and not previous_gate:
            blocker = f"前序阶段 {previous.split('_')[0]} 尚未形成阶段门"
            ready = False
        elif previous_gate and previous_gate.get("state") not in {
            "completed",
            "not_applicable",
        }:
            blocker = f"前序阶段 {previous.split('_')[0]} 状态为 {previous_gate.get('state', 'unknown')}"
            ready = False
        rows.append(
            {
                "stage": stage,
                "object_type": object_type,
                "state": state,
                "ready": ready,
                "blocker": blocker,
                "previous_stage": previous,
                "gate": gate or {},
            }
        )
    next_row = next(
        (
            row
            for row in rows
            if row["ready"]
            and row["state"]
            not in {"completed", "not_applicable", "applied", "archived"}
        ),
        None,
    )
    return {
        "scope": {"source": source, "chapter": chapter, "chapter_id": chapter_id},
        "stages": rows,
        "next_action": next_row or {},
    }


def dashboard(source: str = "", chapter: str = "") -> dict[str, Any]:
    counts, review_statuses = object_metrics(source, chapter)
    readiness = workflow_readiness(source, chapter)
    generation = generation_status()
    generation["corpus_split"] = (
        corpus_split_status(source, chapter)
        if source and chapter
        else {"current": False}
    )
    generation["relation"] = (
        relation_status(source, chapter)
        if source and chapter
        else {"current": False, "existing": 0}
    )
    plans = list_review_plans(source, chapter)
    evidence_scopes = list_evidence_scopes()[:8]
    result = {
        "scope": {"source": source, "chapter": chapter},
        "counts": counts,
        "review_statuses": review_statuses,
        "stages": stage_summary(source, chapter, counts, readiness),
        "plans": plans,
        "evidence_scopes": evidence_scopes,
        "readiness": readiness,
        "generation_status": generation,
    }
    result["guidance"] = workflow_guidance(
        source,
        chapter,
        counts,
        readiness,
        plans,
        generation,
        evidence_scopes,
    )
    return result


GUIDANCE_STAGE_LABELS = {
    "B1_chapter": "Chapter",
    "B2_segment": "Segment",
    "B3_element_draft": "Element 草案",
    "B4_corpus_segment": "CorpusSegment",
    "B5_element_bind": "Element 绑定",
    "B6_entity": "Entity",
    "B7_relation": "Relation",
    "B8_evidence": "Evidence",
    "B9_confidence": "ConfidenceAssessment",
    "B10_term": "Term",
    "B11_cross_chapter_merge": "跨篇实体归并",
    "P1_package_delivery": "交付包",
}


def _guide_action(
    action: str,
    label: str,
    page: str,
    **params: Any,
) -> dict[str, Any]:
    return {"action": action, "label": label, "page": page, "params": params}


def _generation_action(
    stage: str,
    counts: dict[str, int],
) -> tuple[str, str, dict[str, Any]] | None:
    if stage == "B3_element_draft":
        return "生成 Element 草案", "B2 已完成，使用双模型抽取并验证历史要素", _guide_action(
            "extract_element", "前往双模型抽取", "generate", stage=stage, anchor="element-extraction"
        )
    if stage == "B4_corpus_segment":
        return "切分 CorpusSegment", "B3 已完成，按审定 Element 进行双模型句级切分", _guide_action(
            "split_corpus", "前往语义切分", "generate", stage=stage, anchor="corpus-split"
        )
    if stage == "B5_element_bind" and counts.get("element_unbound", 0):
        return "重新绑定 Element", f"仍有 {counts['element_unbound']} 个 Element 尚未绑定审定句段", _guide_action(
            "bind_element", "前往重新绑定", "generate", stage=stage, anchor="element-bind"
        )
    if stage == "B6_entity":
        return "治理 Entity", "B5 已完成，检查本批实体、消歧冲突并创建 B6 审核计划", _guide_action(
            "govern_entity", "前往实体治理", "entity", stage=stage
        )
    if stage == "B7_relation":
        return "生成 Relation 草案", "B6 已完成，使用双模型提出并验证关系命题", _guide_action(
            "infer_relation", "前往关系推理", "relation", stage=stage
        )
    if stage == "B8_evidence":
        return "准备并生成 Evidence", "先完成相关史籍篇章拆分、索引快照和候选生成", _guide_action(
            "prepare_evidence", "前往证据索引", "evidence", stage=stage
        )
    if stage == "B9_confidence":
        return "生成置信评估", "B8 已完成，从审定 Evidence 生成 ConfidenceAssessment", _guide_action(
            "generate_assessment", "前往置信评估", "evidence", stage=stage
        )
    if stage == "B11_cross_chapter_merge":
        return "处理 B11", "检查跨篇实体归并候选；候选为零时登记不适用", _guide_action(
            "handle_b11", "前往 B11", "review", stage=stage, anchor="b11"
        )
    if stage == "P1_package_delivery":
        return "生成交付包", "B11 已完成，汇总审定对象、证据和置信评估", _guide_action(
            "generate_package", "前往生成交付包", "evidence", stage=stage
        )
    return None


def _evidence_generation_action(
    stage: str,
    source: str,
    chapter: str,
    scopes: list[dict[str, Any]],
) -> tuple[str, str, dict[str, Any]] | None:
    scope = next(
        (
            row for row in scopes
            if str(row.get("target", {}).get("source", "")) in {"", source}
            and normalize_title_key(row.get("target", {}).get("chapter", ""))
            in {"", normalize_title_key(chapter)}
        ),
        None,
    )
    if stage == "B8_evidence":
        if not scope:
            return "定义 Evidence 范围", "先明确目标篇章需要索引的相关史籍和篇章", _guide_action(
                "define_evidence_scope", "前往定义证据范围", "evidence", stage=stage
            )
        if not scope.get("latest_complete"):
            return "准备 Evidence 索引语料", "相关史籍必须先完成篇章与句级拆分，再构建不可变索引快照", _guide_action(
                "build_evidence_index", "前往准备索引", "evidence", stage=stage, scope_id=scope.get("scope_id", "")
            )
        return "生成 Evidence 候选", "索引快照已经完整，可以生成并机器校验证据候选", _guide_action(
            "generate_evidence", "前往生成 Evidence", "evidence", stage=stage, scope_id=scope.get("scope_id", "")
        )
    if stage == "B9_confidence":
        return "生成置信评估", "从同一索引快照的审定 Evidence 生成 ConfidenceAssessment", _guide_action(
            "generate_assessment", "前往置信评估", "evidence", stage=stage, scope_id=(scope or {}).get("scope_id", "")
        )
    if stage == "P1_package_delivery":
        return "生成交付包", "汇总 B1-B11 审定对象、证据、置信评估和术语", _guide_action(
            "generate_package", "前往生成交付包", "evidence", stage=stage, scope_id=(scope or {}).get("scope_id", "")
        )
    return None


def workflow_guidance(
    source: str = "",
    chapter: str = "",
    counts: dict[str, int] | None = None,
    readiness: dict[str, Any] | None = None,
    plans: list[dict[str, Any]] | None = None,
    generation: dict[str, Any] | None = None,
    evidence_scopes: list[dict[str, Any]] | None = None,
    jobs: list[dict[str, Any]] | None = None,
    revisions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Resolve one authoritative next action from persisted workflow state."""
    counts = counts if counts is not None else object_counts(source, chapter)
    readiness = readiness if readiness is not None else workflow_readiness(source, chapter)
    plans = plans if plans is not None else list_review_plans(source, chapter)
    generation = generation if generation is not None else generation_status()
    evidence_scopes = evidence_scopes if evidence_scopes is not None else list_evidence_scopes()
    revisions = revisions if revisions is not None else list_revision_queues()
    jobs = jobs or []
    ready_rows = {str(row.get("stage", "")): row for row in readiness.get("stages", [])}
    latest_plans = {
        stage: next((plan for plan in plans if plan.get("stage") == stage), None)
        for stage in PIPELINE_STAGES
    }
    completed_states = {"completed", "not_applicable", "published"}

    journey = [
        {
            "key": "ingestion",
            "label": "导入批次",
            "state": "completed" if generation.get("batch_count") else "ready",
            "count": int(generation.get("batch_count", 0)),
        },
        {
            "key": "traceability",
            "label": "基础可追溯层",
            "state": "completed" if readiness.get("scope", {}).get("chapter_id") else "not_started",
            "count": int(counts.get("chapter", 0)) + int(counts.get("segment", 0)),
        },
    ]
    for stage, (object_type, _layer) in PIPELINE_STAGES.items():
        row = ready_rows.get(stage, {})
        plan = latest_plans.get(stage) or {}
        gate_state = str(row.get("state") or "not_started")
        journey_state = (
            gate_state
            if gate_state in completed_states
            else str(plan.get("state") or gate_state)
        )
        journey.append(
            {
                "key": stage,
                "label": GUIDANCE_STAGE_LABELS.get(stage, object_type),
                "state": journey_state,
                "count": int(counts.get(object_type, 0)),
                "blocker": str(row.get("blocker", "")),
                "plan_id": str((latest_plans.get(stage) or {}).get("plan_id", "")),
            }
        )

    def result(
        current_step: str,
        state: str,
        title: str,
        summary: str,
        action: dict[str, Any] | None,
        blockers: list[str] | None = None,
    ) -> dict[str, Any]:
        completed = sum(row["state"] in completed_states for row in journey)
        return {
            "current_step": current_step,
            "state": state,
            "title": title,
            "summary": summary,
            "blockers": blockers or [],
            "primary_action": action or {},
            "progress": {"completed": completed, "total": len(journey)},
            "journey": journey,
        }

    relevant_jobs = [
        job for job in jobs
        if not source or str(job.get("payload", {}).get("source", "")) in {"", source}
        if not chapter or str(job.get("payload", {}).get("chapter", "")) in {"", chapter}
    ]
    active = next((job for job in relevant_jobs if job.get("state") in {"queued", "running"}), None)
    if active:
        return result(
            "job",
            str(active["state"]),
            "后台作业正在执行",
            f"{active.get('operation', '作业')} 尚未完成，请等待结果后再继续",
            _guide_action("view_job", "查看作业", "overview", job_id=active.get("job_id", "")),
        )
    latest_job = relevant_jobs[0] if relevant_jobs else None
    if latest_job and latest_job.get("state") == "failed":
        error = str(latest_job.get("error") or "请打开作业日志查看失败原因")
        return result(
            "job",
            "failed",
            "最近一次作业执行失败",
            f"{latest_job.get('operation', '作业')} 未完成：{error}",
            _guide_action(
                "view_job", "查看失败日志", "overview",
                job_id=latest_job.get("job_id", ""),
            ),
            ["失败作业不会自动重试；核对日志和输入后重新预演"],
        )

    scoped_revisions = [
        row for row in revisions
        if str(row.get("pipeline_stage", "")) in PIPELINE_STAGES
        and str(row.get("source_name", "")) in {"", source}
        and normalize_title_key(row.get("chapter_title", ""))
        in {"", normalize_title_key(chapter)}
    ]
    if scoped_revisions:
        first = scoped_revisions[0]
        return result(
            str(first.get("pipeline_stage", "revision")),
            "needs_revision",
            "存在必须先处理的修订",
            f"{len(scoped_revisions)} 条审核对象需要修订，修订完成前不应推进后续阶段",
            _guide_action(
                "revise", "前往处理修订", "review",
                stage=first.get("pipeline_stage", ""), anchor="revisions",
            ),
        )

    if not generation.get("batch_count") and not generation.get("candidate_count"):
        return result(
            "ingestion", "ready", "尚无可导入的史料候选",
            "先由管理员上传或接收外部提交，完成人工确认后材料才会进入导入候选",
            _guide_action("record_sources", "前往史料录入", "submissions"),
        )
    if not generation.get("batch_count"):
        return result(
            "ingestion", "ready", "尚未确认导入批次",
            "先从原始语料候选中选择本批范围并登记不可变批次",
            _guide_action("confirm_ingestion", "前往确认导入", "generate", anchor="ingestion"),
        )
    if not source:
        return result(
            "scope", "blocked", "尚未选择史籍",
            "先从顶部选择本次要处理的史籍",
            None, ["史籍范围为空"],
        )
    if not chapter or not readiness.get("scope", {}).get("chapter_id"):
        return result(
            "traceability", "ready", "需要生成基础可追溯层",
            "选择已完成导入批次、史籍和目标篇章，生成 SourceFile、Chapter 与 Segment",
            _guide_action("generate_traceability", "前往基础拆解", "generate", anchor="traceability"),
        )

    for stage, (object_type, _layer) in PIPELINE_STAGES.items():
        row = ready_rows.get(stage, {})
        if str(row.get("state", "")) in completed_states:
            continue
        plan = latest_plans.get(stage)
        if plan and plan.get("state") != "archived":
            plan_state = str(plan.get("state", ""))
            common = {"stage": stage, "plan_id": plan.get("plan_id", "")}
            if plan_state in {"planned", "blocked", "blocked_dependency", "blocked_data_sync", "blocked_stage_gate", "blocked_snapshot"}:
                return result(stage, "planned", f"{stage.split('_')[0]} 审核计划等待推送", f"{plan['object_count']} 个对象已经编入审核计划", _guide_action("dispatch", "前往推送飞书", "review", **common))
            if plan_state in {"dispatching"}:
                return result(stage, "running", "正在推送审核任务", "等待当前推送作业完成，请勿重复点击", _guide_action("open_plan", "查看审核计划", "review", **common))
            if plan_state in {"dispatched", "reviewing", "partial"}:
                return result(stage, "reviewing", f"{stage.split('_')[0]} 正在飞书审核", "完成飞书决定后回到操作台拉取结果", _guide_action("refresh", "前往拉取审核结果", "review", **common))
            if plan_state == "review_completed":
                return result(stage, "review_completed", f"{stage.split('_')[0]} 审核结果待回写", "审核决定已经拉取，本地业务对象尚未应用审定结果", _guide_action("apply", "前往回写审定内容", "review", **common))
            if plan_state in {"applied", "cancelled"}:
                return result(stage, "applied", f"{stage.split('_')[0]} 计划待归档", "本地处理已经完成，归档后才正式结束本阶段生命周期", _guide_action("archive", "前往归档计划", "review", **common))

        object_count = int(counts.get(object_type, 0))
        generation_step = _evidence_generation_action(
            stage, source, chapter, evidence_scopes
        ) or _generation_action(stage, counts)
        if stage == "B5_element_bind" and counts.get("element_unbound", 0):
            generation_step = _generation_action(stage, counts)
        elif stage in {"B6_entity", "B11_cross_chapter_merge"} and generation_step and bool(row.get("ready")):
            title, summary, action = generation_step
            return result(stage, "ready", title, summary, action)
        elif object_count:
            return result(
                stage, "ready", f"可以审核 {stage.split('_')[0]} {GUIDANCE_STAGE_LABELS.get(stage, object_type)}",
                f"当前范围有 {object_count} 个待审核对象",
                _guide_action("create_plan", f"创建 {stage.split('_')[0]} 审核计划", "review", stage=stage),
            )
        if generation_step and bool(row.get("ready")):
            title, summary, action = generation_step
            return result(stage, "ready", title, summary, action)
        blocker = str(row.get("blocker") or f"{stage.split('_')[0]} 尚无可处理对象")
        return result(stage, "blocked", f"{stage.split('_')[0]} 尚未就绪", blocker, None, [blocker])

    return result(
        "published", "completed", "全部工作流阶段已经完成",
        "可以执行最终发布和交付检查",
        _guide_action("publish", "前往发布", "system"),
    )


def generation_status() -> dict[str, Any]:
    batches = list_ingestion_batches()
    candidates = list_import_candidates()
    source_count = sum(
        1
        for path in iter_notes(VAULT_ROOT / "01_source")
        if read_note(path)[0].get("type") == "source"
    )
    return {
        "batch_count": len(batches),
        "candidate_count": sum(1 for row in candidates if row.get("eligible")),
        "source_count": source_count,
        "latest_batch": batches[0] if batches else {},
        "batches": batches,
    }


def vault_fingerprint() -> str:
    rows: list[str] = []
    roots = [VAULT_ROOT / key for key in DATA_TABLES]
    roots.extend(
        [
            VAULT_ROOT / "raw",
            VAULT_ROOT / "13_review",
            VAULT_ROOT / "15_model_run",
            CONTROL_ROOT / "review_plans",
            CONTROL_ROOT / "stage_states",
            CONTROL_ROOT / "evidence_scopes",
            CONTROL_ROOT / "evidence_snapshots",
            CONTROL_ROOT / "evidence_candidates",
            CONTROL_ROOT / "package_manifests",
            CONTROL_ROOT / "id_registry",
            CONTROL_ROOT / "config",
        ]
    )
    for root in roots:
        if not root.exists():
            continue
        for path in sorted(item for item in root.rglob("*") if item.is_file()):
            if path.suffix.lower() not in {".md", ".txt", ".json"}:
                continue
            rows.append(
                path.relative_to(VAULT_ROOT).as_posix() + ":" + sha256_file(path)
            )
    return sha256_text("\n".join(rows))


def preview_generation(
    kind: str,
    source: str,
    chapter: str,
    limit: int | None,
    batch_name: str = "",
    source_scope: str = "",
    description: str = "",
    include_in_base_sources: list[str] | None = None,
    selected_sources: list[str] | None = None,
    selected_candidate_ids: list[str] | None = None,
    traceability_sources: list[str] | None = None,
    target_chapter: str = "",
    ingestion_batch_id: str = "",
) -> dict[str, Any]:
    if kind == "bootstrap":
        counts = bootstrap_sources(
            True,
            batch_name,
            source_scope,
            description,
            include_in_base_sources,
            selected_sources,
            selected_candidate_ids,
        )
    elif kind == "batch-cancel":
        if not ingestion_batch_id:
            raise ValueError("必须选择需要作废的导入批次")
        return cancel_ingestion_batch(ingestion_batch_id, True)
    elif kind == "traceability":
        selected_sources = traceability_sources or ([source] if source else [])
        target = (target_chapter or chapter).strip()
        if not ingestion_batch_id:
            raise ValueError("基础可追溯层必须先选择一个已完成导入批次")
        if not selected_sources or not target:
            raise ValueError("基础可追溯层必须明确选择批次内至少一部史籍和目标篇章")
        batch = get_ingestion_batch(ingestion_batch_id)
        allowed = {row["title"] for row in batch["sources"]}
        outside = sorted(set(selected_sources) - allowed)
        if outside:
            raise ValueError(f"拆解范围不属于所选导入批次: {outside}")
        counts = Counter()
        batch_sources = {row["title"]: row for row in batch["sources"]}
        unmatched_sources: list[str] = []
        missing_sources: list[str] = []
        for selected_source in selected_sources:
            source_counts = generate_traceability(
                True,
                selected_source,
                target,
                raw_path_override=batch_sources[selected_source].get("snapshot_path") or None,
            )
            counts.update(source_counts)
            if int(source_counts.get("missing_raw", 0)):
                missing_sources.append(selected_source)
            elif int(source_counts.get("chapter", 0)) == 0:
                unmatched_sources.append(selected_source)
        if missing_sources:
            raise ValueError(f"以下史籍缺少可读取的原文快照: {'、'.join(missing_sources)}")
        if unmatched_sources:
            raise ValueError(
                f"目标篇章“{target}”未在以下史籍中识别到: {'、'.join(unmatched_sources)}；"
                "请核对原文篇名，或分别按各史籍的实际篇名拆解"
            )
        counts = dict(counts)
    elif kind == "semantic":
        if not source or not chapter:
            raise ValueError("Element 草案生成必须锁定史籍和篇章，不能对全部范围执行")
        counts = generate_semantic(True, limit, source or None, chapter or None)
    elif kind == "corpus-split":
        return preview_ai_corpus_split(source, chapter)
    elif kind == "element-bind":
        if not source or not chapter:
            raise ValueError("Element 绑定必须锁定史籍和篇章，不能对全部范围执行")
        counts = bind_elements(True, limit, source or None, chapter or None)
    elif kind == "relation":
        return preview_ai_relations(source, chapter)
    elif kind == "relation-reset":
        result = preview_relation_reset(source, chapter)
        return {
            **result,
            "source": source,
            "chapter": chapter,
            "object_count": result["resettable"],
            "impact_unit": "可安全删除的 draft_ai Relation",
        }
    else:
        raise ValueError(f"未知生成类型: {kind}")
    result = {
        "kind": kind,
        "scope": {"source": source, "chapter": chapter},
        "counts": counts,
    }
    if kind == "bootstrap":
        result["object_count"] = int(counts["ingestion_batches"]) + int(
            counts.get("sources_created", counts["sources"])
        )
    if kind == "batch-cancel":
        if not ingestion_batch_id:
            raise ValueError("必须选择需要作废的导入批次")
        result = cancel_ingestion_batch(ingestion_batch_id, False)
        if not result["can_execute"]:
            raise ValueError("该批次已有下游对象，不能作废")
        return result
    return result


def execute_generation(
    kind: str,
    source: str,
    chapter: str,
    limit: int | None,
    batch_name: str = "",
    source_scope: str = "",
    description: str = "",
    include_in_base_sources: list[str] | None = None,
    selected_sources: list[str] | None = None,
    selected_candidate_ids: list[str] | None = None,
    traceability_sources: list[str] | None = None,
    target_chapter: str = "",
    ingestion_batch_id: str = "",
) -> dict[str, Any]:
    if kind == "bootstrap":
        return bootstrap_sources(
            False,
            batch_name,
            source_scope,
            description,
            include_in_base_sources,
            selected_sources,
            selected_candidate_ids,
        )
    if kind == "traceability":
        selected_sources = traceability_sources or ([source] if source else [])
        target = (target_chapter or chapter).strip()
        if not ingestion_batch_id:
            raise ValueError("基础可追溯层必须先选择一个已完成导入批次")
        if not selected_sources or not target:
            raise ValueError("基础可追溯层必须明确选择批次内至少一部史籍和目标篇章")
        batch = get_ingestion_batch(ingestion_batch_id)
        allowed = {row["title"] for row in batch["sources"]}
        outside = sorted(set(selected_sources) - allowed)
        if outside:
            raise ValueError(f"拆解范围不属于所选导入批次: {outside}")
        counts = Counter()
        batch_sources = {row["title"]: row for row in batch["sources"]}
        unmatched_sources: list[str] = []
        missing_sources: list[str] = []
        for selected_source in selected_sources:
            source_counts = generate_traceability(
                True,
                selected_source,
                target,
                raw_path_override=batch_sources[selected_source].get("snapshot_path") or None,
            )
            if int(source_counts.get("missing_raw", 0)):
                missing_sources.append(selected_source)
            elif int(source_counts.get("chapter", 0)) == 0:
                unmatched_sources.append(selected_source)
        if missing_sources:
            raise ValueError(f"以下史籍缺少可读取的原文快照: {'、'.join(missing_sources)}")
        if unmatched_sources:
            raise ValueError(
                f"目标篇章“{target}”未在以下史籍中识别到: {'、'.join(unmatched_sources)}；"
                "请核对原文篇名，或分别按各史籍的实际篇名拆解"
            )
        for selected_source in selected_sources:
            counts.update(
                generate_traceability(
                    False,
                    selected_source,
                    target,
                    raw_path_override=batch_sources[selected_source].get("snapshot_path") or None,
                )
            )
        return dict(counts)
    if kind == "semantic":
        if not source or not chapter:
            raise ValueError("Element 草案生成必须锁定史籍和篇章，不能对全部范围执行")
        return generate_semantic(False, limit, source or None, chapter or None)
    if kind == "corpus-split":
        return run_ai_corpus_split(source, chapter)
    if kind == "element-bind":
        if not source or not chapter:
            raise ValueError("Element 绑定必须锁定史籍和篇章，不能对全部范围执行")
        return bind_elements(False, limit, source or None, chapter or None)
    if kind == "relation":
        return run_ai_relations(source, chapter)
    if kind == "relation-reset":
        return reset_relations(source, chapter)
    raise ValueError(f"未知生成类型: {kind}")


def validate_local() -> dict[str, Any]:
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        exit_code = local_check(None, None, None, None, False)
    return {
        "valid": exit_code == 0,
        "exit_code": exit_code,
        "output": output.getvalue(),
    }


def validate_feishu_review_base() -> dict[str, Any]:
    client = create_review_client()
    tables = []
    valid = True
    for key, spec in REVIEW_TABLES.items():
        live = client.fields(spec)
        expected_names = EXPECTED_FIELD_NAMES[spec.record_type]
        missing = sorted(expected_names - set(live))
        extra = sorted(set(live) - expected_names)
        type_mismatches = sorted(
            name
            for name in expected_names & set(live)
            if live[name].field_type != EXPECTED_FIELD_TYPES[spec.record_type][name]
        )
        table_valid = not missing and not extra and not type_mismatches
        valid = valid and table_valid
        tables.append(
            {
                "table": key,
                "valid": table_valid,
                "fields": len(live),
                "missing": missing,
                "extra": extra,
                "type_mismatches": type_mismatches,
            }
        )
    return {"valid": valid, "tables": tables}


def list_revision_queues() -> list[dict[str, Any]]:
    rows = []
    for path in iter_notes(VAULT_ROOT / "13_review" / "review_queue"):
        fields, _ = read_note(path)
        if fields.get("applied_decision") != "needs_revision":
            continue
        editable = editable_revision_content(str(fields.get("queue_id", "")))
        rows.append(
            {
                "queue_id": str(fields.get("queue_id", "")),
                "object_type": str(fields.get("object_type", "")),
                "object_id": str(fields.get("object_id", "")),
                "pipeline_stage": str(fields.get("pipeline_stage", "")),
                "source_name": str(fields.get("source_name", "")),
                "chapter_title": str(fields.get("chapter_title", "")),
                "review_comments": str(fields.get("review_comments", "")),
                "revision_note": str(fields.get("revision_note", "")),
                "review_sync_status": str(fields.get("review_sync_status", "")),
                **editable,
            }
        )
    return rows


def preview_revision(
    queue_id: str,
    note: str,
    field_updates: dict[str, Any] | None = None,
    body: str | None = None,
) -> dict[str, Any]:
    return revise_review_queue(queue_id, note, field_updates, body, True)


def execute_revision(
    queue_id: str,
    note: str,
    field_updates: dict[str, Any] | None = None,
    body: str | None = None,
) -> dict[str, Any]:
    return revise_review_queue(queue_id, note, field_updates, body, False)


def preview_resubmit(queue_id: str) -> dict[str, Any]:
    row = next(
        (item for item in list_revision_queues() if item["queue_id"] == queue_id), None
    )
    if not row:
        raise ValueError("未找到可重新送审的 ReviewQueue")
    if row["review_sync_status"] != "revised":
        raise ValueError("必须先完成修订，再重新送审")
    return {"queue_id": queue_id, "object_count": 1, "stage": row["pipeline_stage"]}


def execute_resubmit(queue_id: str) -> dict[str, Any]:
    preview_resubmit(queue_id)
    return resubmit_review_queue(queue_id)


def _ensure_review_stage_open(payload: dict[str, Any]) -> dict[str, Any] | None:
    readiness = workflow_readiness(
        str(payload.get("source") or ""),
        str(payload.get("chapter") or ""),
    )
    row = next(
        (
            item
            for item in readiness.get("stages", [])
            if item.get("stage") == payload.get("stage")
        ),
        None,
    )
    if row and row.get("state") in {
        "completed",
        "not_applicable",
        "applied",
        "archived",
        "published",
    }:
        raise ValueError("该阶段已经完成，不能重复创建审核计划")
    return row


def _review_plan_statuses(
    payload: dict[str, Any],
    readiness_row: dict[str, Any] | None,
) -> list[str] | None:
    requested = payload.get("statuses")
    if requested:
        return list(requested)
    if readiness_row and readiness_row.get("state") == "invalidated":
        return ["draft_ai", "revised", "approved", "rejected"]
    return None


def preview_review_plan(payload: dict[str, Any]) -> dict[str, Any]:
    readiness_row = _ensure_review_stage_open(payload)
    plan = create_review_plan(
        payload["stage"],
        payload.get("source") or None,
        payload.get("chapter") or None,
        int(payload.get("batch_size", 500)),
        _review_plan_statuses(payload, readiness_row),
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
    readiness_row = _ensure_review_stage_open(payload)
    return create_review_plan(
        payload["stage"],
        payload.get("source") or None,
        payload.get("chapter") or None,
        int(payload.get("batch_size", 500)),
        _review_plan_statuses(payload, readiness_row),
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
    from reviewer_directory import list_reviewers as configured_reviewers

    allowed_reviewer_ids = {item["open_id"] for item in configured_reviewers()}
    if reviewer_id and reviewer_id not in allowed_reviewer_ids:
        raise ValueError("审核人未在当前数据库的审核人目录中启用")
    reviewer_name = ""
    if reviewer_id and action in {"dispatch", "refresh", "apply", "finalize"}:
        try:
            lookup = create_review_client().run(
                [
                    "contact",
                    "+search-user",
                    "--user-ids",
                    reviewer_id,
                    "--as",
                    "user",
                ]
            )
        except LarkError as exc:
            raise ValueError(
                f"审核人 {reviewer_id} 不是当前飞书工作区中可访问的有效 open_id"
            ) from exc
        users = lookup.get("data", {}).get("users", [])
        reviewer = next(
            (user for user in users if str(user.get("open_id")) == reviewer_id),
            None,
        )
        if not reviewer or not reviewer.get("is_activated", True):
            raise ValueError(f"审核人 {reviewer_id} 不存在、未激活或当前账号不可访问")
        reviewer_name = str(reviewer.get("localized_name") or reviewer_id)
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
            "planned",
            "partial",
            "blocked_dependency",
            "blocked_data_sync",
            "blocked_stage_gate",
            "blocked_snapshot",
            "dispatching",
        },
        "refresh": {"dispatched", "reviewing", "review_completed", "partial"},
        "finalize": {"dispatched", "reviewing", "review_completed", "partial"},
        "apply": {"review_completed"},
        "cancel": {
            "planned",
            "partial",
            "blocked_dependency",
            "blocked_data_sync",
            "blocked_stage_gate",
            "blocked_snapshot",
            "stale",
            "dispatched",
            "reviewing",
            "review_completed",
        },
        "archive": {"applied", "cancelled", "review_completed"},
    }
    if action not in allowed_states:
        raise ValueError(f"Unknown review action: {action}")
    eligible = [
        batch for batch in selected if str(batch.get("state")) in allowed_states[action]
    ]
    if not eligible:
        states = sorted({str(batch.get("state") or "unknown") for batch in selected})
        raise ValueError(
            f"Action {action} is not allowed for the selected batch state(s): {', '.join(states)}"
        )
    selected = eligible
    if action == "dispatch" and not reviewer_id:
        raise ValueError("推送审核任务前必须选择审核人")
    result: dict[str, Any] = {
        "plan_id": plan_id,
        "action": action,
        "batch_count": len(selected),
        "object_count": sum(len(batch.get("objects", [])) for batch in selected),
        "batch_indexes": [batch["index"] for batch in selected],
    }
    if reviewer_id:
        result["reviewer"] = {"open_id": reviewer_id, "name": reviewer_name}
    if action == "dispatch":
        result["precheck"] = dispatch_review_plan(None, plan_id, batches or None, True)
    elif action == "apply":
        decisions: Counter[str] = Counter()
        for batch in selected:
            root = (
                VAULT_ROOT
                / "13_review"
                / "review_queue"
                / plan["selection"]["stage"]
                / batch["batch_id"]
            )
            for path in iter_notes(root):
                fields, _ = read_note(path)
                decisions[str(fields.get("human_decision") or "incomplete")] += 1
        result["decisions"] = dict(decisions)
    return result


def list_reviewers() -> list[dict[str, str]]:
    from reviewer_directory import list_reviewers as configured_reviewers

    return configured_reviewers()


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
        return dispatch_review_plan(
            create_review_client(), plan_id, batches or None, False, reviewer_id or None
        )
    if action == "refresh":
        return refresh_reviews(
            create_review_client(), plan_id, batches or None, False, reviewer_id or None
        )
    if action == "apply":
        return apply_review_decisions(
            create_review_client(), plan_id, batches or None, reviewer_id or None
        )
    if action == "finalize":
        return refresh_reviews(
            create_review_client(), plan_id, batches or None, True, reviewer_id or None
        )
    if action == "archive":
        return archive_review_plan(plan_id)
    if action == "cancel":
        return cancel_review_plan(create_review_client(), plan_id, False, True)
    raise ValueError(f"未知审核操作: {action}")


def list_evidence_scopes() -> list[dict[str, Any]]:
    snapshots_by_scope: Counter[str] = Counter()
    latest_by_scope: dict[str, dict[str, Any]] = {}
    assessment_counts: Counter[str] = Counter()
    package_counts: Counter[str] = Counter()
    for path in iter_notes(VAULT_ROOT / "09_confidence_assessment"):
        fields, body = read_note(path)
        if fields.get("type") != "confidence_assessment":
            continue
        snapshot_ids = set(re.findall(r"\bECS_[A-Z0-9]+\b", body))
        snapshot_ids.update(
            str(fields.get(key) or "")
            for key in ("evidence_snapshot_id", "coverage_snapshot_id")
        )
        for snapshot_id in snapshot_ids - {""}:
            assessment_counts[snapshot_id] += 1
    for path in iter_notes(VAULT_ROOT / "12_package_manifest"):
        fields, _body = read_note(path)
        if fields.get("type") != "package_manifest":
            continue
        snapshot_id = str(fields.get("evidence_snapshot_id") or "")
        if snapshot_id:
            package_counts[snapshot_id] += 1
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
        for path in sorted(
            scope_root.glob("*.json"),
            key=lambda item: item.stat().st_mtime,
            reverse=True,
        ):
            try:
                scope = json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                continue
            scope_id = str(scope.get("scope_id", path.stem))
            latest = latest_by_scope.get(scope_id, {})
            snapshot_id = str(latest.get("snapshot_id", ""))
            candidate_root = CONTROL_ROOT / "evidence_candidates" / snapshot_id
            rows.append(
                {
                    **scope,
                    "snapshot_count": snapshots_by_scope[scope_id],
                    "latest_snapshot_id": snapshot_id,
                    "latest_coverage": latest.get("coverage", []),
                    "latest_complete": bool(latest.get("complete"))
                    and int(latest.get("corpus_split_policy_version") or 0) >= 2,
                    "latest_policy_current": int(
                        latest.get("corpus_split_policy_version") or 0
                    )
                    >= 2,
                    "latest_hash_policy_current": int(
                        latest.get("hash_policy_version") or 1
                    )
                    >= 2,
                    "candidate_count": len(list(candidate_root.glob("*.json")))
                    if snapshot_id and candidate_root.exists()
                    else 0,
                    "assessment_count": assessment_counts[snapshot_id],
                    "package_count": package_counts[snapshot_id],
                }
            )
    return rows


def _with_definition_file(
    definition: dict[str, Any], function: Callable[[Path], dict[str, Any]]
) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as temp_dir:
        path = Path(temp_dir) / "scope.json"
        path.write_text(json.dumps(definition, ensure_ascii=False), encoding="utf-8")
        return function(path)


def preview_evidence_scope(definition: dict[str, Any]) -> dict[str, Any]:
    result = _with_definition_file(definition, lambda path: create_scope(path, True))
    result["already_exists"] = (
        CONTROL_ROOT / "evidence_scopes" / f"{result['scope_id']}.json"
    ).exists()
    result["can_execute"] = not result["already_exists"]
    return result


def execute_evidence_scope(definition: dict[str, Any]) -> dict[str, Any]:
    preview = preview_evidence_scope(definition)
    if preview["already_exists"]:
        raise ValueError("相同定义的 EvidenceScope 已存在，不能重复创建")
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
    rollbacks: dict[str, dict[str, Any]] = {}
    rollback_path = root / "rollbacks.ndjson"
    if rollback_path.exists():
        for line in rollback_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                rollback = json.loads(line)
            except json.JSONDecodeError:
                continue
            rollback_event_id = str(rollback.get("review_event_id") or "")
            if rollback_event_id:
                rollbacks[rollback_event_id] = rollback
    for path in root.rglob("*.ndjson"):
        if path == rollback_path:
            continue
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
            rollback = rollbacks.get(event["event_id"])
            event["rolled_back"] = rollback is not None
            event["rolled_back_at"] = str(
                rollback.get("rolled_back_at") if rollback else ""
            )
            events.append(event)
    return sorted(
        events,
        key=lambda row: str(row.get("applied_at") or row.get("reviewed_at") or ""),
        reverse=True,
    )[:limit]


def list_audit_snapshots(limit: int = 100) -> list[dict[str, Any]]:
    rows = []
    for path in (CONTROL_ROOT / "run_audits").glob("*/snapshots/*.json"):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        rows.append(
            {
                "run_id": str(payload.get("run_id", path.parents[1].name)),
                "step": str(payload.get("step", path.stem)),
                "operation": str(payload.get("operation", "")),
                "captured_at": str(payload.get("captured_at", "")),
                "objects": sum(
                    int(value)
                    for value in payload.get("local", {})
                    .get("object_counts", {})
                    .values()
                ),
                "created": int(
                    payload.get("delta_from_previous", {}).get("created", 0)
                ),
                "changed": int(
                    payload.get("delta_from_previous", {}).get("changed", 0)
                ),
                "deleted": int(
                    payload.get("delta_from_previous", {}).get("deleted", 0)
                ),
                "path": path.relative_to(VAULT_ROOT).as_posix(),
            }
        )
    return sorted(rows, key=lambda row: row["captured_at"], reverse=True)[:limit]


def maintenance_preview(action: str, payload: dict[str, Any]) -> dict[str, Any]:
    if action == "publish":
        result = publish_objects(payload.get("source"), payload.get("chapter"), True)
        result["can_execute"] = bool(result.get("publishable"))
        return result
    if action == "rollback":
        return rollback_review_event(payload["event_id"], True)
    if action == "compact":
        return compact_review_queue(
            create_review_client(),
            int(payload.get("keep_completed_batches", 1)),
            True,
            False,
            int(payload.get("completed_retention_days", 30)),
            int(payload.get("model_run_retention_days", 90)),
        )
    if action == "stage-waive":
        if payload.get("stage") != "B11_cross_chapter_merge":
            raise ValueError("可视化豁免仅允许用于 B11 跨篇章归并")
        if not payload.get("chapter_id") or not payload.get("reason"):
            raise ValueError("B11 不适用登记需要篇章 ID 和理由")
        existing_gate = (
            show_stage_gate(payload["stage"], payload["chapter_id"]) or [None]
        )[0]
        if existing_gate and existing_gate.get("state") in {
            "completed",
            "not_applicable",
            "applied",
            "archived",
            "published",
        }:
            raise ValueError("B11 已完成或已登记不适用，不能重复登记")
        source = str(payload.get("source") or "")
        chapters = list_chapters(source) if source else []
        if len(chapters) != 1 or str(chapters[0].get("chapter_id")) != str(
            payload["chapter_id"]
        ):
            raise ValueError("B11 不适用仅允许用于当前史籍恰好包含一个已登记篇章的范围")
        b10_gate = (show_stage_gate("B10_term", payload["chapter_id"]) or [None])[0]
        if not b10_gate or b10_gate.get("state") != "completed":
            raise ValueError("只有 B10 完成后才能登记 B11 不适用")
        return {
            "stage": payload["stage"],
            "chapter_id": payload["chapter_id"],
            "reason": payload["reason"],
            "object_count": 0,
            "state": "not_applicable",
        }
    raise ValueError(f"未知维护操作: {action}")


def execute_maintenance(action: str, payload: dict[str, Any]) -> dict[str, Any]:
    if action == "publish":
        return publish_objects(
            payload.get("source"), payload.get("chapter"), False, True
        )
    if action == "rollback":
        return rollback_review_event(payload["event_id"], False, True)
    if action == "compact":
        return compact_review_queue(
            create_review_client(),
            int(payload.get("keep_completed_batches", 1)),
            False,
            True,
            int(payload.get("completed_retention_days", 30)),
            int(payload.get("model_run_retention_days", 90)),
        )
    if action == "stage-waive":
        return waive_stage(
            payload["stage"],
            payload["chapter_id"],
            payload["reason"],
            payload.get("source", ""),
            payload.get("chapter", ""),
        )
    raise ValueError(f"未知维护操作: {action}")
