"""Versioned Evidence scopes, coverage snapshots, and B8 candidates."""

from __future__ import annotations

import json
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from generate_semantic_assets import (
    CorpusRecord,
    chapter_metadata,
    load_corpus_records,
    ngrams,
    record_output_path,
    source_metadata,
)
from generate_traceability import base_confidence, split_corpus_spans
from directory_layout import chapter_record_path
from settings import (
    CONTENT_VERSION,
    CONTROL_ROOT,
    SCHEMA_VERSION,
    SOURCE_PROFILES,
    VAULT_ROOT,
    normalize_title_key,
    source_profile,
)
from vault_io import (
    atomic_write_json,
    compact_text,
    content_hash,
    generated_write_note,
    iter_notes,
    link_target,
    note_link,
    read_note,
    restore_snapshot,
    sha256_text,
    snapshot_files,
)


EVIDENCE_ROOT = VAULT_ROOT / "08_evidence"
SCOPE_ROOT = CONTROL_ROOT / "evidence_scopes"
SNAPSHOT_ROOT = CONTROL_ROOT / "evidence_snapshots"
CANDIDATE_ROOT = CONTROL_ROOT / "evidence_candidates"
CORPUS_SPLIT_POLICY_VERSION = 2
CORPUS_MUTABLE_STATUSES = {"", "draft_ai", "machine_failed"}
HASH_IGNORED_V1 = {
    "review_status",
    "content_version",
    "feishu_record_id",
    "last_sync",
}
HASH_IGNORED = HASH_IGNORED_V1 | {
    "active_assessment_id",
    "final_confidence",
}


class EvidenceWorkflowError(RuntimeError):
    pass


def now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _load_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise EvidenceWorkflowError(f"File not found: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def read_scope(scope_id: str) -> dict[str, Any]:
    return _load_json(SCOPE_ROOT / f"{scope_id}.json")


def read_snapshot(snapshot_id: str) -> dict[str, Any]:
    return _load_json(SNAPSHOT_ROOT / f"{snapshot_id}.json")


def read_candidate_rows(snapshot_id: str) -> list[dict[str, Any]]:
    root = CANDIDATE_ROOT / snapshot_id
    if not root.exists():
        return []
    return [
        json.loads(path.read_text(encoding="utf-8"))
        for path in sorted(root.glob("*.json"))
    ]


def _scope_rules(scope: dict[str, Any]) -> list[dict[str, Any]]:
    target = scope["target"]
    rules = [
        {
            "source": str(target["source"]),
            "chapters": [str(target["chapter"])],
        }
    ]
    rules.extend(
        {
            "source": str(row["source"]),
            "chapters": [str(value) for value in row.get("chapters", ["*"])],
        }
        for row in scope.get("sources", [])
    )
    return rules


def _matches_scope_rule(
    source_stem: str,
    source_title: str,
    chapter_stem: str,
    chapter_title: str,
    rules: list[dict[str, Any]],
) -> bool:
    for rule in rules:
        if rule["source"] not in {source_stem, source_title}:
            continue
        chapters = rule["chapters"]
        if "*" in chapters:
            return True
        normalized = {normalize_title_key(value) for value in chapters}
        if chapter_stem in chapters or normalize_title_key(chapter_title) in normalized:
            return True
    return False


def _scope_corpus_prepare_plan(scope_id: str) -> dict[str, Any]:
    scope = read_scope(scope_id)
    source_titles, _authors = source_metadata()
    chapter_titles = chapter_metadata()
    rules = _scope_rules(scope)
    segments_by_chapter: dict[tuple[str, str], list[tuple[Path, dict[str, Any], str]]] = {}
    for path in iter_notes(VAULT_ROOT / "04_segment"):
        fields, body = read_note(path)
        if fields.get("type") != "segment":
            continue
        if fields.get("review_status") == "rejected":
            continue
        source_stem = link_target(fields.get("source_id"))
        chapter_stem = link_target(fields.get("chapter_id"))
        source_title = source_titles.get(source_stem, source_stem)
        chapter_title = chapter_titles.get(chapter_stem, chapter_stem)
        if not _matches_scope_rule(
            source_stem,
            source_title,
            chapter_stem,
            chapter_title,
            rules,
        ):
            continue
        relative = path.relative_to(VAULT_ROOT / "04_segment")
        key = (relative.parts[0], chapter_stem)
        segments_by_chapter.setdefault(key, []).append((path, fields, body))

    corpus_by_chapter: dict[tuple[str, str], list[tuple[Path, dict[str, Any], str]]] = {}
    for path in iter_notes(VAULT_ROOT / "05_corpus_segment"):
        fields, body = read_note(path)
        if fields.get("type") != "corpus_segment":
            continue
        relative = path.relative_to(VAULT_ROOT / "05_corpus_segment")
        key = (relative.parts[0], link_target(fields.get("chapter_id")))
        if key in segments_by_chapter:
            corpus_by_chapter.setdefault(key, []).append((path, fields, body))

    snapshot_paths: dict[str, set[str]] = {}
    for path in sorted(SNAPSHOT_ROOT.glob("*.json")):
        payload = _load_json(path)
        snapshot_paths[str(payload.get("snapshot_id", path.stem))] = {
            str(row.get("path", "")) for row in payload.get("records", [])
        }

    affected: list[dict[str, Any]] = []
    total_segments = 0
    desired_records = 0
    current_records = 0
    changed_segments = 0
    for key, segment_rows in sorted(segments_by_chapter.items()):
        current_rows = corpus_by_chapter.get(key, [])
        current_by_segment: dict[str, list[tuple[Path, dict[str, Any], str]]] = {}
        for row in current_rows:
            current_by_segment.setdefault(
                link_target(row[1].get("segment_id")), []
            ).append(row)
        chapter_changed = False
        chapter_desired = 0
        for _path, fields, _body in segment_rows:
            segment_id = str(fields.get("segment_id", ""))
            desired = [
                span.text
                for span in split_corpus_spans(
                    str(fields.get("normalized_text") or fields.get("original_text") or "")
                )
            ]
            current = [
                str(row[1].get("original_text", ""))
                for row in sorted(
                    current_by_segment.get(segment_id, []),
                    key=lambda item: int(item[1].get("sequence_number", 0)),
                )
            ]
            total_segments += 1
            desired_records += len(desired)
            chapter_desired += len(desired)
            current_records += len(current)
            if desired != current:
                changed_segments += 1
                chapter_changed = True
        if not chapter_changed:
            continue
        protected = [
            path.relative_to(VAULT_ROOT).as_posix()
            for path, fields, _body in current_rows
            if str(fields.get("review_status", "")) not in CORPUS_MUTABLE_STATUSES
        ]
        relative_paths = {
            path.relative_to(VAULT_ROOT).as_posix() for path, _fields, _body in current_rows
        }
        blocking_snapshots = sorted(
            snapshot_id
            for snapshot_id, paths in snapshot_paths.items()
            if relative_paths.intersection(paths)
        )
        affected.append(
            {
                "key": key,
                "segments": segment_rows,
                "current": current_rows,
                "desired_records": chapter_desired,
                "protected_paths": protected,
                "blocking_snapshots": blocking_snapshots,
            }
        )
    return {
        "scope_id": scope_id,
        "policy_version": CORPUS_SPLIT_POLICY_VERSION,
        "segments": total_segments,
        "current_corpus_segments": current_records,
        "desired_corpus_segments": desired_records,
        "changed_segments": changed_segments,
        "affected_chapters": len(affected),
        "planned_corpus_segments": sum(row["desired_records"] for row in affected),
        "protected_records": sum(len(row["protected_paths"]) for row in affected),
        "blocking_snapshots": sorted(
            {
                snapshot_id
                for row in affected
                for snapshot_id in row["blocking_snapshots"]
            }
        ),
        "_affected": affected,
    }


def prepare_scope_corpus(
    scope_id: str,
    dry_run: bool = False,
    confirm: bool = False,
) -> dict[str, Any]:
    if not dry_run and not confirm:
        raise EvidenceWorkflowError(
            "Run corpus preparation with --dry-run first, then use --confirm."
        )
    plan = _scope_corpus_prepare_plan(scope_id)
    public = {key: value for key, value in plan.items() if not key.startswith("_")}
    if not plan["affected_chapters"] or dry_run:
        return {
            **public,
            "changed": plan["planned_corpus_segments"],
            "dry_run": dry_run,
        }
    if plan["protected_records"]:
        raise EvidenceWorkflowError(
            "Corpus preparation would replace reviewed CorpusSegment records; "
            "reset or revise the affected review scope first."
        )
    if plan["blocking_snapshots"]:
        raise EvidenceWorkflowError(
            "Corpus preparation would invalidate Evidence snapshots: "
            + ", ".join(plan["blocking_snapshots"])
        )

    old_paths: list[Path] = []
    desired_rows: list[tuple[Path, dict[str, Any], str]] = []
    for chapter in plan["_affected"]:
        source_subdir, chapter_stem = chapter["key"]
        segment_rows = sorted(
            chapter["segments"],
            key=lambda row: int(row[1].get("sequence_number", 0)),
        )
        old_paths.extend(path for path, _fields, _body in chapter["current"])
        chapter_number = int(chapter_stem.rsplit("_", 1)[-1])
        sequence = 1
        for _segment_path, segment_fields, _segment_body in segment_rows:
            segment_stem = str(segment_fields.get("segment_id", ""))
            source_stem = link_target(segment_fields.get("source_id"))
            source_titles, _authors = source_metadata()
            source_title = source_titles.get(source_stem, source_stem)
            normalized = str(
                segment_fields.get("normalized_text")
                or segment_fields.get("original_text")
                or ""
            )
            for span in split_corpus_spans(normalized):
                corpus_stem = f"cseg_{source_subdir}_{chapter_number:04d}_{sequence:05d}"
                path = chapter_record_path(
                    "05_corpus_segment",
                    source_subdir,
                    chapter_stem,
                    sequence,
                    corpus_stem,
                )
                confidence = base_confidence(source_title)
                fields = {
                    "type": "corpus_segment",
                    "corpus_segment_id": corpus_stem,
                    "segment_id": note_link(segment_stem),
                    "source_id": segment_fields.get("source_id", ""),
                    "chapter_id": segment_fields.get("chapter_id", ""),
                    "original_text": span.text,
                    "base_confidence": confidence,
                    "final_confidence": confidence,
                    "review_status": "draft_ai",
                    "text_hash": sha256_text(span.text),
                    "sequence_number": sequence,
                    "schema_version": SCHEMA_VERSION,
                    "content_version": CONTENT_VERSION,
                    "start_offset": span.start,
                    "end_offset": span.end,
                    "active_assessment_id": "",
                    "feishu_record_id": "",
                    "last_sync": "",
                }
                body = (
                    f"# CorpusSegment {corpus_stem}\n\n## Original Text\n{span.text}\n\n"
                    f"## Links\n- Segment: {note_link(segment_stem)}\n"
                    f"- Source: {fields['source_id']}\n- Chapter: {fields['chapter_id']}"
                )
                desired_rows.append((path, fields, body))
                sequence += 1

    transaction_id = "CORPUS_PREP_" + sha256_text(
        f"{scope_id}|{now_text()}"
    )[:20].upper()
    transaction_path = CONTROL_ROOT / "transactions" / f"{transaction_id}.json"
    snapshot_files(
        VAULT_ROOT,
        [*old_paths, *(path for path, _fields, _body in desired_rows)],
        transaction_path,
    )
    try:
        corpus_root = (VAULT_ROOT / "05_corpus_segment").resolve()
        for path in old_paths:
            path.resolve().relative_to(corpus_root)
            path.unlink(missing_ok=True)
        for path, fields, body in desired_rows:
            generated_write_note(path, fields, body)
    except Exception:
        restore_snapshot(VAULT_ROOT, transaction_path)
        raise
    atomic_write_json(
        CONTROL_ROOT / "generation_runs" / "corpus_prepare" / f"{transaction_id}.json",
        {
            "schema": "gigahistoria.corpus_prepare_run",
            "schema_version": 1,
            "transaction_id": transaction_id,
            "created_at": now_text(),
            **public,
        },
    )
    return {
        **public,
        "changed": len(desired_rows),
        "transaction_id": transaction_id,
        "dry_run": False,
    }


def validate_scope_corpus_prepared(scope_id: str) -> dict[str, Any]:
    plan = _scope_corpus_prepare_plan(scope_id)
    if plan["changed_segments"]:
        raise EvidenceWorkflowError(
            f"EvidenceScope has {plan['changed_segments']} Segment records that are not "
            "fully split by the current CorpusSegment policy; run evidence corpus-prepare."
        )
    return {key: value for key, value in plan.items() if not key.startswith("_")}


def create_scope(definition_path: Path, dry_run: bool = False) -> dict[str, Any]:
    raw = _load_json(definition_path)
    target = raw.get("target") or {}
    if not target.get("source") or not target.get("chapter"):
        raise EvidenceWorkflowError("EvidenceScope target requires source and chapter")
    sources = raw.get("sources")
    if not isinstance(sources, list) or not sources:
        raise EvidenceWorkflowError("EvidenceScope requires a non-empty sources list")
    normalized_sources: list[dict[str, Any]] = []
    for row in sources:
        source = str(row.get("source", "")).strip()
        if not source:
            raise EvidenceWorkflowError("Each EvidenceScope source requires source")
        if source not in SOURCE_PROFILES:
            raise EvidenceWorkflowError(f"Unknown source profile: {source}")
        chapters = row.get("chapters") or ["*"]
        normalized_sources.append(
            {
                "source": source,
                "chapters": sorted({str(value).strip() for value in chapters if str(value).strip()}),
                "required": bool(row.get("required", True)),
                "exclusion_reason": str(row.get("exclusion_reason", "")).strip(),
            }
        )
    stable = {
        "target": {
            "source": str(target["source"]).strip(),
            "chapter": str(target["chapter"]).strip(),
        },
        "sources": sorted(normalized_sources, key=lambda row: (row["source"], row["chapters"])),
        "name": str(raw.get("name", "")).strip(),
    }
    scope_id = "ES_" + sha256_text(
        json.dumps(stable, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    )[:16].upper()
    payload = {
        "schema": "gigahistoria.evidence_scope",
        "schema_version": 1,
        "scope_id": scope_id,
        "created_at": now_text(),
        "status": "active",
        **stable,
    }
    atomic_write_json(SCOPE_ROOT / f"{scope_id}.json", payload, dry_run)
    return payload


def _chapter_matches(record: CorpusRecord, chapters: list[str]) -> bool:
    keys = {normalize_title_key(value) for value in chapters}
    return (
        "*" in chapters
        or record.chapter_key in chapters
        or normalize_title_key(record.chapter_title) in keys
    )


def _records_for_scope(scope: dict[str, Any]) -> tuple[list[CorpusRecord], list[dict[str, Any]]]:
    records = load_corpus_records()
    target = scope["target"]
    target_records = [
        row
        for row in records
        if row.source_title == target["source"]
        and (
            target["chapter"] == row.chapter_key
            or normalize_title_key(target["chapter"])
            == normalize_title_key(row.chapter_title)
        )
    ]
    coverage: list[dict[str, Any]] = [
        {
            "source": target["source"],
            "chapters": [target["chapter"]],
            "required": True,
            "role": "target",
            "record_count": len(target_records),
            "status": "complete" if target_records else "not_indexed",
        }
    ]
    selected = list(target_records)
    for item in scope["sources"]:
        matched = [
            row
            for row in records
            if row.source_title == item["source"] and _chapter_matches(row, item["chapters"])
        ]
        status = "complete" if matched else (
            "excluded" if item.get("exclusion_reason") else "not_indexed"
        )
        coverage.append(
            {
                **item,
                "role": "reference",
                "record_count": len(matched),
                "status": status,
            }
        )
        selected.extend(matched)
    unique = {row.path: row for row in selected}
    return [unique[path] for path in sorted(unique)], coverage


def build_snapshot(
    scope_id: str,
    incremental: bool = False,
    allow_partial: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    scope = read_scope(scope_id)
    corpus_preparation = validate_scope_corpus_prepared(scope_id)
    records, coverage = _records_for_scope(scope)
    blocked = [
        row for row in coverage if row["required"] and row["status"] != "complete"
    ]
    if blocked and not allow_partial:
        names = ", ".join(row["source"] for row in blocked)
        raise EvidenceWorkflowError(f"Required EvidenceScope sources are incomplete: {names}")
    rows = []
    for record in records:
        digest = content_hash(record.fields, record.body, HASH_IGNORED)
        rows.append(
            {
                "path": record.path.relative_to(VAULT_ROOT).as_posix(),
                "corpus_segment_id": str(
                    record.fields.get("corpus_segment_id") or record.path.stem
                ),
                "source": record.source_title,
                "chapter": record.chapter_title,
                "content_hash": digest,
            }
        )
    stable = {"scope_id": scope_id, "coverage": coverage, "records": rows}
    snapshot_id = "ECS_" + sha256_text(
        json.dumps(stable, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    )[:20].upper()
    previous = ""
    if incremental:
        candidates = sorted(SNAPSHOT_ROOT.glob("*.json"), key=lambda path: path.stat().st_mtime)
        for path in reversed(candidates):
            payload = _load_json(path)
            if payload.get("scope_id") == scope_id and payload.get("snapshot_id") != snapshot_id:
                previous = str(payload.get("snapshot_id", ""))
                break
    payload = {
        "schema": "gigahistoria.evidence_coverage_snapshot",
        "schema_version": 1,
        "hash_policy_version": 2,
        "corpus_split_policy_version": CORPUS_SPLIT_POLICY_VERSION,
        "corpus_preparation": corpus_preparation,
        "snapshot_id": snapshot_id,
        "created_at": now_text(),
        "scope_id": scope_id,
        "supersedes_snapshot_id": previous,
        "complete": not blocked,
        **stable,
    }
    path = SNAPSHOT_ROOT / f"{snapshot_id}.json"
    if path.exists():
        existing = _load_json(path)
        if existing.get("records") != rows or existing.get("coverage") != coverage:
            raise EvidenceWorkflowError(f"Immutable snapshot collision: {snapshot_id}")
    else:
        atomic_write_json(path, payload, dry_run)
    return payload


def migrate_snapshot_hash_policy(
    snapshot_id: str,
    dry_run: bool = False,
    confirm: bool = False,
) -> dict[str, Any]:
    """Migrate a v1 snapshot after verifying only B9-derived fields changed."""
    if not dry_run and not confirm:
        raise EvidenceWorkflowError(
            "Run migration with --dry-run first, then use --confirm."
        )
    snapshot = read_snapshot(snapshot_id)
    current_version = int(snapshot.get("hash_policy_version", 1))
    if current_version >= 2:
        return {
            "snapshot_id": snapshot_id,
            "from_version": current_version,
            "to_version": current_version,
            "records": len(snapshot.get("records", [])),
            "changed": 0,
        }

    resolved_root = VAULT_ROOT.resolve()
    migrated_rows: list[dict[str, Any]] = []
    for row in snapshot.get("records", []):
        path = (VAULT_ROOT / row["path"]).resolve()
        try:
            path.relative_to(resolved_root)
        except ValueError as exc:
            raise EvidenceWorkflowError(
                f"Snapshot path is outside the vault: {row['path']}"
            ) from exc
        fields, body = read_note(path)
        legacy_fields = dict(fields)
        legacy_fields["active_assessment_id"] = ""
        legacy_fields["final_confidence"] = fields.get("base_confidence", "")
        legacy_hash = content_hash(legacy_fields, body, HASH_IGNORED_V1)
        if legacy_hash != row["content_hash"]:
            raise EvidenceWorkflowError(
                f"Snapshot has non-derived content changes: {row['path']}"
            )
        migrated_rows.append(
            {
                **row,
                "legacy_content_hash": row["content_hash"],
                "content_hash": content_hash(fields, body, HASH_IGNORED),
            }
        )

    if not dry_run:
        migrated = {
            **snapshot,
            "hash_policy_version": 2,
            "hash_policy_migrated_at": now_text(),
            "hash_policy_migration_reason": (
                "B9-derived active_assessment_id and final_confidence are excluded "
                "from immutable corpus content hashing."
            ),
            "records": migrated_rows,
        }
        atomic_write_json(SNAPSHOT_ROOT / f"{snapshot_id}.json", migrated)
    return {
        "snapshot_id": snapshot_id,
        "from_version": current_version,
        "to_version": 2,
        "records": len(migrated_rows),
        "changed": len(migrated_rows),
        "dry_run": dry_run,
    }


def _load_snapshot_records(snapshot: dict[str, Any]) -> list[CorpusRecord]:
    result: list[CorpusRecord] = []
    resolved_root = VAULT_ROOT.resolve()
    for row in snapshot["records"]:
        path = (VAULT_ROOT / row["path"]).resolve()
        try:
            path.relative_to(resolved_root)
        except ValueError as exc:
            raise EvidenceWorkflowError(
                f"Snapshot path is outside the vault: {row['path']}"
            ) from exc
        fields, body = read_note(path)
        if content_hash(fields, body, HASH_IGNORED) != row["content_hash"]:
            raise EvidenceWorkflowError(f"Snapshot content changed: {row['path']}")
        text = str(fields.get("original_text", "")).strip()
        profile = source_profile(row["source"])
        result.append(
            CorpusRecord(
                path,
                fields,
                body,
                text,
                row["source"],
                row["chapter"],
                profile["subdir"],
                str(fields.get("chapter_id", "")).strip("[]"),
            )
        )
    return result


def validate_snapshot_integrity(snapshot_id: str) -> dict[str, Any]:
    snapshot = read_snapshot(snapshot_id)
    if not snapshot.get("complete"):
        raise EvidenceWorkflowError(
            f"Evidence snapshot is not complete: {snapshot_id}"
        )
    records = _load_snapshot_records(snapshot)
    return {
        "snapshot_id": snapshot_id,
        "scope_id": str(snapshot.get("scope_id", "")),
        "records": len(records),
    }


def _reconcile_candidate_run(
    snapshot_id: str,
    current_candidate_ids: set[str],
    current_evidence_ids: set[str],
    threshold: float,
    top_k: int,
    dry_run: bool,
) -> tuple[int, int]:
    candidate_root = CANDIDATE_ROOT / snapshot_id
    removed = 0
    protected: list[dict[str, str]] = []
    for path in sorted(candidate_root.glob("*.json")):
        if path.stem in current_candidate_ids:
            continue
        payload = _load_json(path)
        evidence_id = str(payload.get("evidence_id", ""))
        evidence_paths = (
            list(EVIDENCE_ROOT.rglob(f"{evidence_id}.md"))
            if evidence_id
            else []
        )
        evidence_path = evidence_paths[0] if evidence_paths else None
        removable = True
        if evidence_path:
            fields, body = read_note(evidence_path)
            removable = (
                fields.get("review_status") in {"draft_ai", "unreviewed", ""}
                and f"CoverageSnapshot: {snapshot_id}" in body
            )
        if removable:
            removed += 1
            if not dry_run:
                path.unlink(missing_ok=True)
                if evidence_path:
                    evidence_path.unlink(missing_ok=True)
        else:
            protected.append(
                {
                    "candidate_id": path.stem,
                    "evidence_id": evidence_id,
                    "path": (
                        evidence_path.relative_to(VAULT_ROOT).as_posix()
                        if evidence_path
                        else ""
                    ),
                }
            )
    if not dry_run:
        run_seed = json.dumps(
            {
                "snapshot_id": snapshot_id,
                "threshold": threshold,
                "top_k": top_k,
                "candidate_ids": sorted(current_candidate_ids),
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        run_id = (
            f"EVRUN_{datetime.now():%Y%m%d_%H%M%S_%f}_"
            f"{sha256_text(run_seed)[:8].upper()}"
        )
        atomic_write_json(
            CONTROL_ROOT / "generation_runs" / "evidence" / f"{run_id}.json",
            {
                "schema": "gigahistoria.evidence_generation_run",
                "run_id": run_id,
                "created_at": now_text(),
                "snapshot_id": snapshot_id,
                "threshold": threshold,
                "top_k": top_k,
                "candidate_ids": sorted(current_candidate_ids),
                "evidence_ids": sorted(current_evidence_ids),
                "removed_stale": removed,
                "protected_stale": protected,
            },
        )
        if protected:
            atomic_write_json(
                CONTROL_ROOT
                / "reconciliation_reports"
                / f"{run_id}_protected.json",
                {
                    "schema": "gigahistoria.reconciliation_report",
                    "run_id": run_id,
                    "reason": "reviewed evidence is no longer generated",
                    "objects": protected,
                },
            )
    return removed, len(protected)


def _candidate_pairs(
    targets: list[CorpusRecord],
    references: list[CorpusRecord],
    threshold: float,
    top_k: int,
) -> list[dict[str, Any]]:
    index: dict[str, set[int]] = {}
    for number, target in enumerate(targets):
        for gram in ngrams(target.text):
            index.setdefault(gram, set()).add(number)
    output: list[dict[str, Any]] = []
    for reference in references:
        candidate_indexes: set[int] = set()
        for gram in ngrams(reference.text):
            candidate_indexes.update(index.get(gram, set()))
        scored: list[tuple[float, CorpusRecord, str]] = []
        reference_text = compact_text(reference.text)
        for number in candidate_indexes:
            target = targets[number]
            target_text = compact_text(target.text)
            matcher = SequenceMatcher(None, target_text, reference_text, autojunk=False)
            block = matcher.find_longest_match()
            score = matcher.ratio()
            if score < threshold or block.size < 4:
                continue
            aligned = reference_text[block.b : block.b + block.size]
            scored.append((score, target, aligned))
        for score, target, aligned in sorted(scored, key=lambda row: row[0], reverse=True)[:top_k]:
            output.append(
                {
                    "target": target,
                    "reference": reference,
                    "score": round(score, 6),
                    "aligned_text": aligned,
                }
            )
    return output


def generate_candidates(
    snapshot_id: str,
    threshold: float = 0.18,
    top_k: int = 5,
    dry_run: bool = False,
) -> dict[str, int]:
    snapshot = read_snapshot(snapshot_id)
    if not snapshot.get("complete"):
        raise EvidenceWorkflowError("Formal B8 candidates require a complete coverage snapshot")
    if int(snapshot.get("corpus_split_policy_version", 0)) < CORPUS_SPLIT_POLICY_VERSION:
        raise EvidenceWorkflowError(
            "Evidence snapshot predates the required CorpusSegment split policy; "
            "prepare the scope corpus and build a new snapshot."
        )
    scope = read_scope(snapshot["scope_id"])
    records = _load_snapshot_records(snapshot)
    target = scope["target"]
    targets = [
        row
        for row in records
        if row.source_title == target["source"]
        and (
            target["chapter"] == row.chapter_key
            or normalize_title_key(target["chapter"])
            == normalize_title_key(row.chapter_title)
        )
    ]
    references = [row for row in records if row not in targets]
    pairs = _candidate_pairs(targets, references, threshold, top_k)
    _source_titles, source_authors = source_metadata()
    created = 0
    current_candidate_ids: set[str] = set()
    current_evidence_ids: set[str] = set()
    for pair in pairs:
        target_record: CorpusRecord = pair["target"]
        reference: CorpusRecord = pair["reference"]
        seed = "|".join(
            (
                snapshot_id,
                target_record.path.stem,
                reference.path.stem,
                pair["aligned_text"],
            )
        )
        candidate_id = "EVC_" + sha256_text(seed)[:20].upper()
        evidence_id = "ev_" + sha256_text(seed)[:20]
        current_candidate_ids.add(candidate_id)
        current_evidence_ids.add(evidence_id)
        target_group = source_profile(target_record.source_title)["independence_group"]
        reference_group = source_profile(reference.source_title)["independence_group"]
        increment_type = "同源复述" if target_group == reference_group else "纯注释"
        metadata = {
            "candidate_id": candidate_id,
            "evidence_id": evidence_id,
            "snapshot_id": snapshot_id,
            "scope_id": snapshot["scope_id"],
            "target_path": target_record.path.relative_to(VAULT_ROOT).as_posix(),
            "reference_path": reference.path.relative_to(VAULT_ROOT).as_posix(),
            "target_corpus_segment_id": target_record.path.stem,
            "reference_corpus_segment_id": reference.path.stem,
            "target_source": target_record.source_title,
            "reference_source": reference.source_title,
            "target_chapter": target_record.chapter_title,
            "reference_chapter": reference.chapter_title,
            "score": pair["score"],
            "aligned_text": pair["aligned_text"],
            "independence_relation": (
                "same_group" if target_group == reference_group else "independent_group"
            ),
            "created_at": now_text(),
        }
        atomic_write_json(
            CANDIDATE_ROOT / snapshot_id / f"{candidate_id}.json",
            metadata,
            dry_run,
        )
        fields = {
            "type": "evidence",
            "evidence_id": evidence_id,
            "corpus_segment_id": note_link(target_record.path),
            "annotated_text": pair["aligned_text"],
            "content": reference.text,
            "modern_explanation": (
                f"覆盖快照 {snapshot_id} 的文本对应候选；相似度 {pair['score']:.3f}，"
                "证据作用须经 B8 人工确认。"
            ),
            "author": source_authors.get(
                link_target(reference.fields.get("source_id")),
                "",
            ),
            "increment_type": increment_type,
            "variant_detail": "",
            "annotation_source_id": reference.fields.get("source_id", ""),
            "annotation_source_classification": source_profile(
                reference.source_title
            )["classification"],
            "annotation_chapter_id": reference.fields.get("chapter_id", ""),
            "annotation_corpus_segment_id": note_link(reference.path),
            "related_entity_ids": [],
            "review_status": "draft_ai",
            "content_version": 1,
            "schema_version": SCHEMA_VERSION,
            "occurrence_index": max(
                1,
                compact_text(target_record.text).count(
                    compact_text(pair["aligned_text"])
                ),
            ),
            "feishu_record_id": "",
            "last_sync": "",
        }
        body = (
            f"# Evidence {evidence_id}\n\n"
            f"## 目标原文\n{target_record.text}\n\n"
            f"## 来源原文\n{reference.text}\n\n"
            f"## 对齐文本\n{pair['aligned_text']}\n\n"
            f"## 覆盖信息\n"
            f"- EvidenceScope: {snapshot['scope_id']}\n"
            f"- CoverageSnapshot: {snapshot_id}\n"
            f"- Candidate: {candidate_id}\n"
            f"- Target: {note_link(target_record.path)}\n"
            f"- Reference: {note_link(reference.path)}\n"
        )
        generated_write_note(
            record_output_path(EVIDENCE_ROOT, target_record, evidence_id),
            fields,
            body,
            dry_run,
        )
        created += 1
    removed, protected = _reconcile_candidate_run(
        snapshot_id,
        current_candidate_ids,
        current_evidence_ids,
        threshold,
        top_k,
        dry_run,
    )
    return {
        "targets": len(targets),
        "references": len(references),
        "candidates": created,
        "removed_stale": removed,
        "protected_stale": protected,
    }


def snapshots_for_evidence(evidence_ids: list[str]) -> dict[str, str]:
    wanted = {str(evidence_id) for evidence_id in evidence_ids if evidence_id}
    found: dict[str, str] = {}
    if not wanted:
        return found
    for path in CANDIDATE_ROOT.rglob("*.json"):
        payload = _load_json(path)
        evidence_id = str(payload.get("evidence_id", ""))
        if evidence_id not in wanted:
            continue
        found[evidence_id] = str(payload.get("snapshot_id", ""))
        if len(found) == len(wanted):
            break
    return found


def snapshot_for_evidence(evidence_id: str) -> str:
    return snapshots_for_evidence([evidence_id]).get(evidence_id, "")


def validate_evidence_gate(
    evidence_ids: list[str],
    snapshot_map: dict[str, str] | None = None,
) -> list[str]:
    errors: list[str] = []
    snapshot_map = snapshot_map or snapshots_for_evidence(evidence_ids)
    snapshot_errors: dict[str, str] = {}
    for snapshot_id in sorted(set(snapshot_map.values()) - {""}):
        snapshot = read_snapshot(snapshot_id)
        if not snapshot.get("complete"):
            snapshot_errors[snapshot_id] = f"incomplete snapshot {snapshot_id}"
            continue
        try:
            validate_snapshot_integrity(snapshot_id)
        except EvidenceWorkflowError as exc:
            snapshot_errors[snapshot_id] = str(exc)
    for evidence_id in evidence_ids:
        snapshot_id = snapshot_map.get(evidence_id, "")
        if not snapshot_id:
            errors.append(f"{evidence_id}: missing candidate registry")
            continue
        if snapshot_id in snapshot_errors:
            errors.append(f"{evidence_id}: {snapshot_errors[snapshot_id]}")
    return errors
