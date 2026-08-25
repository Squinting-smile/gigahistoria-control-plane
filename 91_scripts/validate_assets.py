#!/usr/bin/env python3
"""Validate live Base schemas and local notes against the v3 contract."""

from __future__ import annotations

import argparse
import re
from collections import Counter
from pathlib import Path
from typing import Any

from settings import (
    ALL_TABLES,
    CONTENT_VERSION,
    DATA_TABLES,
    EXPECTED_FIELD_COUNTS,
    EXPECTED_FIELD_NAMES,
    EXPECTED_FIELD_MULTIPLE,
    EXPECTED_FIELD_TYPES,
    EXPECTED_SELECT_OPTIONS,
    LOCAL_CONTROL_FIELDS,
    REVIEW_TABLES,
    REVIEW_STATUSES,
    SCHEMA_VERSION,
    VAULT_ROOT,
    normalize_select_value,
)
from sync_feishu import LarkError, LiveField
from review_platform import ReviewPlatformClient, create_review_client
from vault_io import iter_notes, read_note, sha256_text, write_note


FIELD_RENAMES = {
    "entity": {"element_id": "element_ids"},
    "term": {"term": "canonical_zh"},
    "external_character": {"char_id": "ext_char_id", "character": "substitute_char"},
    "ingestion_batch": {"notes": "description"},
}

ELEMENT_TYPE_ALIASES = {
    "人物": "person", "地点": "location", "地點": "location", "事件": "event",
    "行为": "action", "行為": "action", "物品": "object", "组织": "organization",
    "組織": "organization", "时间": "time", "時間": "time", "术语": "term", "術語": "term",
}

STATUS_ALIASES = {"待推送": "pending", "完成": "completed", "失败": "failed", "失敗": "failed"}
TEXT_FIELDS_WITHOUT_ASCII = {
    "segment": {"original_text", "normalized_text"},
    "corpus_segment": {"original_text"},
    "evidence": {"content"},
}


def schema_check(client: ReviewPlatformClient) -> tuple[int, dict[str, dict[str, LiveField]]]:
    failures = 0
    schemas: dict[str, dict[str, LiveField]] = {}
    total = 0
    expected_total = 0
    base_totals: Counter[str] = Counter()
    for _key, spec in ALL_TABLES.items():
        schema = client.fields(spec)
        schemas[spec.table_id] = schema
        count = len(schema)
        total += count
        expected_total += EXPECTED_FIELD_COUNTS[spec.record_type]
        base_name = "Review" if spec.base_token == REVIEW_TABLES["review_queue"].base_token else "Data"
        base_totals[base_name] += count
        expected = EXPECTED_FIELD_COUNTS[spec.record_type]
        expected_names = EXPECTED_FIELD_NAMES[spec.record_type]
        live_names = set(schema)
        missing = sorted(expected_names - live_names)
        extra = sorted(live_names - expected_names)
        type_mismatches = sorted(
            (
                name,
                EXPECTED_FIELD_TYPES[spec.record_type][name],
                schema[name].field_type,
            )
            for name in expected_names & live_names
            if schema[name].field_type != EXPECTED_FIELD_TYPES[spec.record_type][name]
        )
        option_mismatches = sorted(
            (
                name,
                sorted(EXPECTED_SELECT_OPTIONS[(spec.record_type, name)]),
                sorted(schema[name].options),
            )
            for name in expected_names & live_names
            if (spec.record_type, name) in EXPECTED_SELECT_OPTIONS
            and schema[name].options != frozenset(
                EXPECTED_SELECT_OPTIONS[(spec.record_type, name)]
            )
        )
        multiple_mismatches = sorted(
            (
                name,
                EXPECTED_FIELD_MULTIPLE[(spec.record_type, name)],
                schema[name].multiple,
            )
            for name in expected_names & live_names
            if (spec.record_type, name) in EXPECTED_FIELD_MULTIPLE
            and schema[name].multiple
            != EXPECTED_FIELD_MULTIPLE[(spec.record_type, name)]
        )
        valid = (
            count == expected
            and not missing
            and not extra
            and not type_mismatches
            and not option_mismatches
            and not multiple_mismatches
        )
        print(
            f"[{'OK' if valid else 'MISMATCH'}] {spec.record_type}: "
            f"live={count} expected={expected}"
        )
        if missing:
            print(f"  missing fields: {', '.join(missing)}")
        if extra:
            print(f"  extra fields: {', '.join(extra)}")
        for name, expected_type, live_type in type_mismatches:
            print(f"  type {name}: live={live_type} expected={expected_type}")
        for name, expected_options, live_options in option_mismatches:
            print(
                f"  options {name}: live={live_options} expected={expected_options}"
            )
        for name, expected_multiple, live_multiple in multiple_mismatches:
            print(
                f"  multiple {name}: live={live_multiple} "
                f"expected={expected_multiple}"
            )
        failures += not valid
    print(
        f"Data Base total: {base_totals['Data']} fields "
        f"(expected {sum(EXPECTED_FIELD_COUNTS[s.record_type] for s in DATA_TABLES.values())})"
    )
    print(
        f"Review Base total: {base_totals['Review']} fields "
        f"(expected {sum(EXPECTED_FIELD_COUNTS[s.record_type] for s in REVIEW_TABLES.values())})"
    )
    print(f"All Base fields: {total} (expected {expected_total})")
    failures += total != expected_total
    return failures, schemas


def local_schemas() -> dict[str, dict[str, LiveField]]:
    schemas: dict[str, dict[str, LiveField]] = {}
    for spec in ALL_TABLES.values():
        names = EXPECTED_FIELD_NAMES[spec.record_type]
        schemas[spec.table_id] = {
            name: LiveField(
                name,
                EXPECTED_FIELD_TYPES[spec.record_type][name],
                frozenset(EXPECTED_SELECT_OPTIONS.get((spec.record_type, name), set())),
                "",
                "local contract",
            )
            for name in names
        }
    return schemas


def migrate_fields(record_type: str, fields: dict[str, Any], schema: dict[str, LiveField]) -> bool:
    changed = False
    for old, new in FIELD_RENAMES.get(record_type, {}).items():
        if old in fields and new not in fields:
            fields[new] = fields.pop(old)
            changed = True
    for name, value in list(fields.items()):
        normalized = normalize_select_value(name, value)
        if name == "element_type" and isinstance(value, str):
            normalized = ELEMENT_TYPE_ALIASES.get(value, normalized)
        if name == "status" and isinstance(value, str):
            normalized = STATUS_ALIASES.get(value, normalized)
        if normalized != value:
            fields[name] = normalized
            changed = True
    if record_type == "ingestion_batch":
        for obsolete in ("source_count", "segment_count", "corpus_segment_count"):
            if obsolete in fields:
                fields.pop(obsolete)
                changed = True
    for name in schema:
        if name not in fields:
            fields[name] = ""
            changed = True
    if "schema_version" in schema and not fields.get("schema_version"):
        fields["schema_version"] = SCHEMA_VERSION
        changed = True
    if "content_version" in schema and not fields.get("content_version"):
        fields["content_version"] = CONTENT_VERSION
        changed = True
    return changed


def validate_note(
    path: Path, record_type: str, schema: dict[str, LiveField], fix: bool
) -> tuple[list[str], bool]:
    fields, body = read_note(path)
    changed = migrate_fields(record_type, fields, schema) if fix else False
    errors: list[str] = []
    if fields.get("type") != record_type:
        errors.append(f"type={fields.get('type')!r}, expected {record_type!r}")
    unknown = sorted(set(fields) - set(schema) - LOCAL_CONTROL_FIELDS)
    if unknown:
        errors.append("unknown fields: " + ", ".join(unknown))
    missing = sorted(set(schema) - set(fields))
    if missing:
        errors.append("missing fields: " + ", ".join(missing))
    for name, live in schema.items():
        value = fields.get(name)
        if value in (None, "", []):
            continue
        if live.field_type == "select" and live.options:
            normalized = normalize_select_value(name, value)
            if (
                name == "status"
                and value == "archived"
                and record_type in {"review_batch", "model_run"}
            ):
                continue
            if normalized not in live.options:
                errors.append(f"{name}={value!r} is not a live option")
        if live.field_type == "number" and not isinstance(value, (int, float)):
            try:
                float(str(value))
            except ValueError:
                errors.append(f"{name}={value!r} is not numeric")
    if fields.get("review_status") not in (None, "", *REVIEW_STATUSES):
        errors.append(f"invalid review_status={fields.get('review_status')!r}")
    for name in TEXT_FIELDS_WITHOUT_ASCII.get(record_type, set()):
        value = str(fields.get(name, ""))
        if any(char.isascii() and char.isalpha() for char in value):
            errors.append(f"{name} contains ASCII letters")
    if fix and changed:
        write_note(path, fields, body)
    return errors, changed


def evidence_gate_errors_by_id() -> dict[str, list[str]]:
    from evidence_workflow import snapshots_for_evidence, validate_evidence_gate

    evidence_ids: list[str] = []
    for path in iter_notes(VAULT_ROOT / "08_evidence"):
        fields, _body = read_note(path)
        if fields.get("type") == "evidence":
            evidence_ids.append(str(fields.get("evidence_id") or path.stem))
    if not evidence_ids:
        return {}
    snapshot_map = snapshots_for_evidence(evidence_ids)
    errors = validate_evidence_gate(evidence_ids, snapshot_map)
    grouped: dict[str, list[str]] = {evidence_id: [] for evidence_id in evidence_ids}
    for error in errors:
        evidence_id, separator, detail = error.partition(": ")
        grouped.setdefault(evidence_id, []).append(detail if separator else error)
    return grouped


def local_check(
    client: ReviewPlatformClient | None, schemas: dict[str, dict[str, LiveField]] | None,
    directory: str | None, limit: int | None, fix: bool,
) -> int:
    schemas = schemas or local_schemas()
    specs = [ALL_TABLES[directory]] if directory else list(ALL_TABLES.values())
    totals: Counter[str] = Counter()
    shown = 0
    evidence_errors = (
        evidence_gate_errors_by_id()
        if any(spec.record_type == "evidence" for spec in specs)
        else {}
    )
    all_stems = {
        path.stem
        for spec in ALL_TABLES.values()
        for path in iter_notes(VAULT_ROOT / spec.directory)
    }
    for spec in specs:
        seen_ids: dict[str, Path] = {}
        for path in iter_notes(VAULT_ROOT / spec.directory):
            fields, _ = read_note(path)
            if fields.get("type") != spec.record_type:
                continue
            errors, changed = validate_note(path, spec.record_type, schemas[spec.table_id], fix)
            fields, body = read_note(path)
            links = set()
            for value in list(fields.values()) + [body]:
                links.update(re.findall(r"\[\[([^\]|]+)", str(value)))
            missing_links = sorted(
                link
                for link in links
                if link
                and link not in all_stems
                and spec.record_type not in REVIEW_TABLES
            )
            if missing_links:
                errors.append("missing links: " + ", ".join(missing_links[:20]))
            if spec.record_type in {"segment", "corpus_segment"}:
                text = str(
                    fields.get("normalized_text")
                    if spec.record_type == "segment"
                    else fields.get("original_text", "")
                )
                if fields.get("text_hash") and fields.get("text_hash") != sha256_text(text):
                    errors.append("text_hash does not match current text")
            if spec.record_type == "evidence":
                evidence_id = str(fields.get("evidence_id") or path.stem)
                errors.extend(evidence_errors.get(evidence_id, []))
            if spec.record_type == "confidence_assessment" and "CoverageSnapshot:" not in body:
                errors.append("assessment is missing CoverageSnapshot")
            local_id = str(fields.get(spec.id_field, "")).strip()
            if not local_id:
                errors.append(f"missing local primary ID: {spec.id_field}")
            elif local_id in seen_ids:
                errors.append(
                    f"duplicate {spec.id_field}={local_id!r}; "
                    f"first seen at {seen_ids[local_id].relative_to(VAULT_ROOT)}"
                )
            else:
                seen_ids[local_id] = path
            totals["notes"] += 1
            totals["fixed"] += changed
            if errors:
                totals["invalid"] += 1
                if shown < 100:
                    print(f"[INVALID] {path.relative_to(VAULT_ROOT)}")
                    for error in errors:
                        print(f"  - {error}")
                    shown += 1
            if limit is not None and totals["notes"] >= limit:
                break
        if limit is not None and totals["notes"] >= limit:
            break
    print(f"Local notes: {totals['notes']}; invalid: {totals['invalid']}; fixed: {totals['fixed']}")
    if totals["invalid"] > shown:
        print(f"Suppressed {totals['invalid'] - shown} additional invalid-note reports.")
    return 1 if totals["invalid"] else 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("schema", help="Compare the live Review Base with its field contract.")
    local = sub.add_parser("local", help="Validate local frontmatter against live schemas.")
    local.add_argument("--directory", choices=sorted(ALL_TABLES))
    local.add_argument("--limit", type=int)
    local.add_argument("--fix", action="store_true", help="Normalize aliases and add missing live fields.")
    all_parser = sub.add_parser("all", help="Run live schema and local checks.")
    all_parser.add_argument("--directory", choices=sorted(DATA_TABLES))
    all_parser.add_argument("--limit", type=int)
    all_parser.add_argument("--fix", action="store_true")
    args = parser.parse_args()
    try:
        if args.command == "schema":
            client = create_review_client()
            failures, _ = schema_check(client)
            raise SystemExit(1 if failures else 0)
        if args.command == "all":
            client = create_review_client()
            failures, _ = schema_check(client)
        else:
            failures = 0
        local_fail = local_check(None, None, args.directory, args.limit, args.fix)
        raise SystemExit(1 if failures or local_fail else 0)
    except LarkError as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
