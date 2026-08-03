"""Build delivery manifests from one completed Evidence coverage snapshot."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from evidence_workflow import (
    EvidenceWorkflowError,
    read_candidate_rows,
    read_scope,
    read_snapshot,
    validate_snapshot_integrity,
)
from review_workflow import require_stage_gate
from settings import (
    CONTENT_VERSION,
    CONTROL_ROOT,
    SCHEMA_VERSION,
    VAULT_ROOT,
    normalize_title_key,
    source_profile,
)
from vault_io import (
    atomic_write_json,
    generated_write_note,
    iter_notes,
    link_target,
    note_link,
    read_note,
    sha256_text,
)
from sync_feishu import REVIEW_HASH_IGNORED, content_hash


PACKAGE_ROOT = VAULT_ROOT / "12_package_manifest"
FINAL_STATUSES = {"approved", "published"}


def _by_id(directory: str, record_type: str, id_field: str) -> dict[str, tuple[Path, dict[str, Any], str]]:
    result: dict[str, tuple[Path, dict[str, Any], str]] = {}
    for path in iter_notes(VAULT_ROOT / directory):
        fields, body = read_note(path)
        if fields.get("type") != record_type:
            continue
        object_id = str(fields.get(id_field) or path.stem)
        result[object_id] = (path, fields, body)
    return result


def _stage_status(fields: dict[str, Any], stage: str) -> str:
    value = fields.get("stage_review_statuses", "")
    if isinstance(value, str) and value:
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return ""
        if isinstance(parsed, dict):
            return str(parsed.get(stage, ""))
    return ""


def generate_package(snapshot_id: str, dry_run: bool = False) -> dict[str, int | str]:
    validate_snapshot_integrity(snapshot_id)
    snapshot = read_snapshot(snapshot_id)
    if not snapshot.get("complete"):
        raise EvidenceWorkflowError("Package generation requires a complete coverage snapshot")
    scope = read_scope(str(snapshot["scope_id"]))
    target = scope["target"]
    target_rows = [
        row
        for row in snapshot["records"]
        if row["source"] == target["source"]
        and normalize_title_key(row["chapter"])
        == normalize_title_key(target["chapter"])
    ]
    if not target_rows:
        raise EvidenceWorkflowError("Coverage snapshot contains no target CorpusSegment")

    corpus_ids = [str(row["corpus_segment_id"]) for row in target_rows]
    corpus_index = _by_id("05_corpus_segment", "corpus_segment", "corpus_segment_id")
    missing_corpus = [
        object_id
        for object_id in corpus_ids
        if object_id not in corpus_index
        or corpus_index[object_id][1].get("review_status") not in FINAL_STATUSES
    ]
    if missing_corpus:
        raise EvidenceWorkflowError(
            f"Package target has {len(missing_corpus)} unapproved CorpusSegment records"
        )
    first_corpus_fields = corpus_index[corpus_ids[0]][1]
    chapter_id = link_target(first_corpus_fields.get("chapter_id"))
    if not chapter_id:
        raise EvidenceWorkflowError("Package target CorpusSegment has no chapter_id")
    require_stage_gate("B11_cross_chapter_merge", chapter_id)

    evidence_index = _by_id("08_evidence", "evidence", "evidence_id")
    candidates = read_candidate_rows(snapshot_id)
    unresolved_evidence = []
    evidence_ids = []
    for candidate in candidates:
        evidence_id = str(candidate["evidence_id"])
        row = evidence_index.get(evidence_id)
        if not row or row[1].get("review_status") not in FINAL_STATUSES | {"rejected"}:
            unresolved_evidence.append(evidence_id)
        elif row[1].get("review_status") in FINAL_STATUSES:
            evidence_ids.append(evidence_id)
    if unresolved_evidence:
        raise EvidenceWorkflowError(
            f"Package snapshot has {len(unresolved_evidence)} unresolved Evidence records"
        )

    assessment_index = _by_id(
        "09_confidence_assessment",
        "confidence_assessment",
        "assessment_id",
    )
    assessment_ids: list[str] = []
    for corpus_id in corpus_ids:
        _path, fields, _body = corpus_index[corpus_id]
        assessment_id = link_target(fields.get("active_assessment_id"))
        assessment = assessment_index.get(assessment_id)
        if (
            not assessment_id
            or not assessment
            or assessment[1].get("review_status") not in FINAL_STATUSES
            or f"CoverageSnapshot: {snapshot_id}" not in assessment[2]
        ):
            raise EvidenceWorkflowError(
                f"CorpusSegment {corpus_id} has no approved assessment for {snapshot_id}"
            )
        assessment_ids.append(assessment_id)

    first_path = VAULT_ROOT / target_rows[0]["path"]
    relative = first_path.relative_to(VAULT_ROOT / "05_corpus_segment")
    source_key, chapter_key = relative.parts[:2]
    element_root = VAULT_ROOT / "06_element" / source_key / chapter_key
    relation_root = VAULT_ROOT / "10_relation" / source_key / chapter_key
    entity_ids: set[str] = set()
    for path in iter_notes(element_root):
        fields, _body = read_note(path)
        if fields.get("type") != "element":
            continue
        if (
            fields.get("review_status") not in FINAL_STATUSES
            or _stage_status(fields, "B5_element_bind") != "approved"
        ):
            raise EvidenceWorkflowError(f"Element is not fully approved: {path.name}")
        entity_id = link_target(fields.get("entity_id"))
        if entity_id:
            entity_ids.add(entity_id)

    relation_ids: list[str] = []
    for path in iter_notes(relation_root):
        fields, _body = read_note(path)
        if fields.get("type") != "relation":
            continue
        if fields.get("review_status") not in FINAL_STATUSES:
            raise EvidenceWorkflowError(f"Relation is not approved: {path.name}")
        relation_ids.append(str(fields.get("relation_id") or path.stem))
        entity_ids.update(
            value
            for value in (
                link_target(fields.get("from_entity_id")),
                link_target(fields.get("to_entity_id")),
            )
            if value
        )

    entity_index = _by_id("07_entity", "entity", "entity_id")
    entity_by_reference = dict(entity_index)
    entity_by_reference.update(
        {
            path.stem: row
            for row in entity_index.values()
            for path in [row[0]]
        }
    )
    unresolved_entities = [
        entity_id
        for entity_id in entity_ids
        if entity_id not in entity_by_reference
        or entity_by_reference[entity_id][1].get("review_status") not in FINAL_STATUSES
    ]
    if unresolved_entities:
        raise EvidenceWorkflowError(
            f"Package has {len(unresolved_entities)} unapproved Entity records"
        )

    package_id = "pkg_" + sha256_text(
        f"{snapshot_id}|{target['source']}|{target['chapter']}"
    )[:20]
    fields = {
        "type": "package_manifest",
        "package_id": package_id,
        "package_name": f"{target['source']}·{target['chapter']}审定资产包",
        "package_type": "event_package",
        "status": "draft",
        "client_delivery_status": "",
        "corpus_segment_ids": [note_link(value) for value in corpus_ids],
        "evidence_ids": [note_link(value) for value in sorted(set(evidence_ids))],
        "entity_ids": [note_link(value) for value in sorted(entity_ids)],
        "relation_ids": [note_link(value) for value in sorted(set(relation_ids))],
        "assessment_ids": [note_link(value) for value in sorted(set(assessment_ids))],
        "evidence_snapshot_id": snapshot_id,
        "review_status": "draft_ai",
        "schema_version": SCHEMA_VERSION,
        "content_version": CONTENT_VERSION,
        "feishu_record_id": "",
        "last_sync": "",
    }
    body = (
        f"# Package {fields['package_name']}\n\n"
        f"- EvidenceScope: {snapshot['scope_id']}\n"
        f"- CoverageSnapshot: {snapshot_id}\n"
        f"- CorpusSegment: {len(corpus_ids)}\n"
        f"- Evidence: {len(evidence_ids)}\n"
        f"- Entity: {len(entity_ids)}\n"
        f"- Relation: {len(relation_ids)}\n"
        f"- ConfidenceAssessment: {len(assessment_ids)}\n"
    )
    output = (
        PACKAGE_ROOT
        / "event_package"
        / source_profile(target["source"])["subdir"]
        / chapter_key
        / f"{package_id}.md"
    )
    generated_write_note(output, fields, body, dry_run)
    manifest_paths: set[Path] = {
        corpus_index[value][0] for value in corpus_ids
    }
    manifest_paths.update(
        evidence_index[value][0] for value in evidence_ids if value in evidence_index
    )
    manifest_paths.update(
        assessment_index[value][0]
        for value in assessment_ids
        if value in assessment_index
    )
    manifest_paths.update(path for path in iter_notes(element_root))
    manifest_paths.update(path for path in iter_notes(relation_root))
    manifest_paths.update(
        entity_by_reference[value][0]
        for value in entity_ids
        if value in entity_by_reference
    )
    segment_ids = {
        link_target(corpus_index[value][1].get("segment_id"))
        for value in corpus_ids
    }
    segment_index = _by_id("04_segment", "segment", "segment_id")
    manifest_paths.update(
        segment_index[value][0] for value in segment_ids if value in segment_index
    )
    chapter_index = _by_id("03_chapter", "chapter", "chapter_id")
    if chapter_id in chapter_index:
        manifest_paths.add(chapter_index[chapter_id][0])
    element_stems = {
        path.stem for path in manifest_paths if "06_element" in path.parts
    }
    for term_path in iter_notes(VAULT_ROOT / "11_term"):
        term_fields, _term_body = read_note(term_path)
        term_element_links = [
            *term_fields.get("element_ids", []),
            term_fields.get("source_element_id", ""),
        ]
        if any(
            link_target(value) in element_stems
            for value in term_element_links
            if value
        ):
            manifest_paths.add(term_path)
    manifest_paths.add(output)
    manifest_rows = []
    for object_path in sorted(manifest_paths):
        if object_path == output and dry_run and not output.exists():
            object_fields, object_body = fields, body
        else:
            object_fields, object_body = read_note(object_path)
        ignored = set(REVIEW_HASH_IGNORED)
        if object_fields.get("type") == "package_manifest":
            ignored.update({"status", "client_delivery_status"})
        manifest_rows.append(
            {
                "path": object_path.relative_to(VAULT_ROOT).as_posix(),
                "type": str(object_fields.get("type", "")),
                "content_hash": content_hash(
                    object_fields,
                    object_body,
                    ignored,
                ),
            }
        )
    if not dry_run:
        atomic_write_json(
            CONTROL_ROOT / "package_manifests" / f"{package_id}.json",
            {
                "schema": "gigahistoria.package_manifest_snapshot",
                "schema_version": 1,
                "package_id": package_id,
                "snapshot_id": snapshot_id,
                "chapter_id": chapter_id,
                "objects": manifest_rows,
            },
        )
    return {
        "package_id": package_id,
        "corpus_segments": len(corpus_ids),
        "evidence": len(evidence_ids),
        "entities": len(entity_ids),
        "relations": len(relation_ids),
        "assessments": len(assessment_ids),
        "manifest_objects": len(manifest_rows),
    }
