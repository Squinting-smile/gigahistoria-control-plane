"""Generate B9 assessments from approved Evidence in one coverage snapshot."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from evidence_workflow import (
    EvidenceWorkflowError,
    read_candidate_rows,
    read_scope,
    read_snapshot,
    validate_snapshot_integrity,
)
from generate_semantic_assets import CorpusRecord, downgrade, record_output_path
from settings import (
    CONTENT_VERSION,
    SCHEMA_VERSION,
    VAULT_ROOT,
    normalize_title_key,
    source_profile,
)
from vault_io import generated_write_note, iter_notes, link_target, note_link, read_note, sha256_text


ASSESSMENT_ROOT = VAULT_ROOT / "09_confidence_assessment"
EVIDENCE_ROOT = VAULT_ROOT / "08_evidence"


def _approved_evidence() -> dict[str, tuple[Path, dict[str, Any]]]:
    result: dict[str, tuple[Path, dict[str, Any]]] = {}
    for path in iter_notes(EVIDENCE_ROOT):
        fields, _ = read_note(path)
        if fields.get("type") != "evidence" or fields.get("review_status") != "approved":
            continue
        evidence_id = str(fields.get("evidence_id") or path.stem)
        result[evidence_id] = (path, fields)
    return result


def _target_records(snapshot: dict[str, Any], scope: dict[str, Any]) -> list[CorpusRecord]:
    result: list[CorpusRecord] = []
    target = scope["target"]
    for row in snapshot["records"]:
        if (
            row["source"] != target["source"]
            or normalize_title_key(target["chapter"])
            != normalize_title_key(row["chapter"])
        ):
            continue
        path = VAULT_ROOT / row["path"]
        fields, body = read_note(path)
        if fields.get("review_status") == "rejected":
            continue
        result.append(
            CorpusRecord(
                path,
                fields,
                body,
                str(fields.get("original_text", "")),
                row["source"],
                row["chapter"],
                source_profile(row["source"])["subdir"],
                link_target(fields.get("chapter_id")),
            )
        )
    return result


def generate_assessments(snapshot_id: str, dry_run: bool = False) -> dict[str, int]:
    validate_snapshot_integrity(snapshot_id)
    snapshot = read_snapshot(snapshot_id)
    if not snapshot.get("complete"):
        raise EvidenceWorkflowError("B9 requires a complete coverage snapshot")
    scope = read_scope(snapshot["scope_id"])
    candidates = read_candidate_rows(snapshot_id)
    approved = _approved_evidence()
    by_target: dict[str, list[tuple[dict[str, Any], Path, dict[str, Any]]]] = {}
    for candidate in candidates:
        evidence_id = str(candidate["evidence_id"])
        if evidence_id not in approved:
            continue
        evidence_path, evidence_fields = approved[evidence_id]
        by_target.setdefault(str(candidate["target_corpus_segment_id"]), []).append(
            (candidate, evidence_path, evidence_fields)
        )

    created = 0
    targets = _target_records(snapshot, scope)
    for target in targets:
        target_id = str(target.fields.get("corpus_segment_id") or target.path.stem)
        evidence_rows = by_target.get(target_id, [])
        groups = {
            source_profile(str(candidate["reference_source"]))["independence_group"]
            for candidate, _path, _fields in evidence_rows
        }
        if len(groups) >= 2:
            breadth = "2个以上独立来源"
            independence = "cross_verified"
        elif len(groups) == 1:
            breadth = "仅1个独立来源"
            target_group = source_profile(target.source_title)["independence_group"]
            independence = (
                "same_tradition" if target_group in groups else "different_tradition"
            )
        else:
            breadth = "无交叉来源"
            independence = "single_source"
        consistency = (
            "single_source"
            if not evidence_rows
            else (
                "完全一致"
                if all(float(candidate["score"]) >= 0.55 for candidate, _path, _fields in evidence_rows)
                else "部分一致有差异"
            )
        )
        base = str(target.fields.get("base_confidence", "D"))
        final = downgrade(base, 2 if not evidence_rows else (1 if len(groups) == 1 else 0))
        assessment_id = "asm_" + sha256_text(f"{snapshot_id}|{target_id}")[:20]
        previous = link_target(target.fields.get("active_assessment_id"))
        supporting = [
            note_link(path) for _candidate, path, _fields in evidence_rows
        ]
        fields = {
            "type": "confidence_assessment",
            "assessment_id": assessment_id,
            "corpus_segment_id": note_link(target.path),
            "consistency_level": consistency,
            "source_breadth": breadth,
            "source_independence": independence,
            "base_confidence": base,
            "final_confidence": final,
            "adjustment_reason": "",
            "supporting_evidence_ids": supporting,
            "opposing_evidence_ids": [],
            "controversy_status": "none",
            "supersedes_id": note_link(previous) if previous else "",
            "review_status": "draft_ai",
            "content_version": CONTENT_VERSION,
            "schema_version": SCHEMA_VERSION,
            "is_current": False,
            "feishu_record_id": "",
            "last_sync": "",
        }
        body = (
            f"# ConfidenceAssessment {assessment_id}\n\n"
            f"## 评估结果\n"
            f"- 已审 Evidence: {len(evidence_rows)} 条\n"
            f"- 独立来源组: {len(groups)} 个\n"
            f"- CoverageSnapshot: {snapshot_id}\n"
            f"- Base: {base}\n"
            f"- Final: {final}\n"
            f"- Breadth: {breadth}\n"
            f"- Independence: {independence}\n"
            f"- Approved Evidence: {len(evidence_rows)}\n"
        )
        generated_write_note(
            record_output_path(ASSESSMENT_ROOT, target, assessment_id),
            fields,
            body,
            dry_run,
        )
        created += 1
    return {
        "targets": len(targets),
        "approved_evidence": len(approved),
        "assessments": created,
    }
