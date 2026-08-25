#!/usr/bin/env python3
"""Validate Base schemas and support the Feishu review workspace."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from settings import (
    CONTROL_ROOT,
    FEISHU_MODE,
    LOCAL_CONTROL_FIELDS,
    REVIEWABLE_TYPES,
    STAGE_ALLOWED_DISPATCH_STATUSES,
    REVIEW_TABLES,
    SOURCE_PROFILES,
    TABLE_ID_TO_SPEC,
    VAULT_ROOT,
    TableSpec,
    normalize_select_value,
)
from vault_io import content_hash, iter_notes, link_target, read_note


BUSINESS_HASH_IGNORED = {
    "feishu_record_id", "last_sync", "sync_content_hash", "review_queue_record_id",
    "review_queue_hash", "review_comments", "human_decision",
}
QUEUE_HASH_IGNORED = {
    "local_apply_status", "applied_at", "reviewer", "reviewed_at",
    "assignment_status", "sync_status", "sync_error",
}
BATCH_HASH_IGNORED = {
    "review_plan_id", "evidence_snapshot_id", "status", "completed_at",
    "approved_count", "rejected_count", "needs_revision_count",
    "success_count", "fail_count",
}
SYNC_HASH_IGNORED = BUSINESS_HASH_IGNORED
REVIEW_HASH_IGNORED = BUSINESS_HASH_IGNORED | {
    "review_status",
    "stage_review_statuses",
}


@dataclass(frozen=True)
class LiveField:
    name: str
    field_type: str
    options: frozenset[str]
    link_table: str
    responsibility: str
    multiple: bool | None = None


class LarkError(RuntimeError):
    pass


def response_records(result: dict[str, Any]) -> list[dict[str, Any]]:
    data = result.get("data", {})
    rows = data.get("records") or data.get("items")
    if isinstance(rows, list):
        return rows
    field_names = data.get("fields", [])
    matrix = data.get("data", [])
    record_ids = data.get("record_id_list", [])
    if not isinstance(field_names, list) or not isinstance(matrix, list):
        return []
    return [
        {
            "record_id": str(record_ids[index]) if index < len(record_ids) else "",
            "fields": dict(zip(field_names, row)),
        }
        for index, row in enumerate(matrix)
        if isinstance(row, list)
    ]


class LarkClient:
    def __init__(self, *, allow_disabled_readonly: bool = False) -> None:
        if FEISHU_MODE == "disabled" and not allow_disabled_readonly:
            raise LarkError("当前实例为离线试用模式，飞书审核接口未启用")
        self.executable = shutil.which("lark-cli.cmd") or shutil.which("lark-cli")
        if not self.executable:
            raise LarkError("lark-cli is not installed or is not on PATH")
        self.env = os.environ.copy()
        self.env["LARKSUITE_CLI_NO_UPDATE_NOTIFIER"] = "1"
        self.env["LARKSUITE_CLI_NO_SKILLS_NOTIFIER"] = "1"
        self.readonly_only = allow_disabled_readonly

    def run(self, args: list[str]) -> dict[str, Any]:
        command = next((arg for arg in args if arg.startswith("+")), "")
        read_commands = {
            "+url-resolve", "+table-list", "+field-list", "+record-get",
            "+record-list", "+search-user",
        }
        if getattr(self, "readonly_only", False) and command not in read_commands:
            raise LarkError("离线配置连接只允许读取飞书结构")
        read_only = command in read_commands
        attempts = 3 if read_only else 1
        process: subprocess.CompletedProcess[str] | None = None
        for attempt in range(attempts):
            try:
                process = subprocess.run(
                    [self.executable, *args],
                    cwd=VAULT_ROOT,
                    env=self.env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=300,
                )
            except subprocess.TimeoutExpired as exc:
                if attempt + 1 == attempts:
                    raise LarkError(
                        f"lark-cli timed out after 300 seconds: {command or args[:2]}"
                    ) from exc
                time.sleep(2 ** attempt)
                continue
            if (
                process.returncode
                and read_only
                and attempt + 1 < attempts
                and any(
                    token in (process.stderr + process.stdout).lower()
                    for token in ("timeout", "temporarily", "rate limit", "429", "503")
                )
            ):
                time.sleep(2 ** attempt)
                continue
            break
        if process is None:
            raise LarkError("lark-cli did not start")
        if process.returncode:
            message = process.stderr.strip() or process.stdout.strip()
            raise LarkError(message[:2000])
        try:
            result = json.loads(process.stdout)
        except json.JSONDecodeError as exc:
            raise LarkError(f"Invalid lark-cli JSON: {process.stdout[:500]}") from exc
        if isinstance(result, dict) and result.get("ok") is False:
            raise LarkError(json.dumps(result.get("error", result), ensure_ascii=False))
        return result

    def json_file_args(self, payload: object) -> tuple[list[str], Path]:
        scripts_dir = CONTROL_ROOT / "tmp"
        scripts_dir.mkdir(parents=True, exist_ok=True)
        handle = tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", suffix=".json", prefix="_lark_",
            dir=scripts_dir, delete=False,
        )
        with handle:
            json.dump(payload, handle, ensure_ascii=False)
        path = Path(handle.name)
        return ["--json", f"@{path.resolve()}"], path

    def fields(self, spec: TableSpec) -> dict[str, LiveField]:
        result = self.run([
            "base", "+field-list", "--base-token", spec.base_token,
            "--table-id", spec.table_id, "--limit", "200", "--as", "user", "--format", "json",
        ])
        rows = result.get("data", {}).get("fields", [])
        fields: dict[str, LiveField] = {}
        for row in rows:
            description = str(row.get("description", ""))
            responsibility = description[1 : description.find("]")] if description.startswith("[") and "]" in description else ""
            fields[row["name"]] = LiveField(
                row["name"], row.get("type", ""),
                frozenset(option.get("name", "") for option in row.get("options", [])),
                row.get("link_table", ""), responsibility, row.get("multiple"),
            )
        return fields

    def record_get(self, spec: TableSpec, record_id: str) -> dict[str, Any]:
        return self.run([
            "base", "+record-get", "--base-token", spec.base_token,
            "--table-id", spec.table_id, "--record-id", record_id,
            "--as", "user", "--format", "json",
        ])

    def record_list(
        self,
        spec: TableSpec,
        field_names: list[str] | None = None,
        filter_json: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        offset = 0
        while True:
            args = [
                "base", "+record-list", "--base-token", spec.base_token,
                "--table-id", spec.table_id, "--offset", str(offset),
                "--limit", "200", "--as", "user", "--format", "json",
            ]
            for name in field_names or []:
                args.extend(["--field-id", name])
            temp_path: Path | None = None
            if filter_json:
                json_args, temp_path = self.json_file_args(filter_json)
                args.extend(["--filter-json", json_args[1]])
            try:
                result = self.run(args)
            finally:
                if temp_path:
                    temp_path.unlink(missing_ok=True)
            data = result.get("data", {})
            page = response_records(result)
            records.extend(page)
            if not data.get("has_more"):
                break
            if not page:
                raise LarkError("Record list reported more pages but returned no rows")
            offset += len(page)
        return records

    def record_upsert(self, spec: TableSpec, fields: dict[str, Any], record_id: str = "") -> dict[str, Any]:
        json_args, temp_path = self.json_file_args(fields)
        try:
            args = [
                "base", "+record-upsert", "--base-token", spec.base_token,
                "--table-id", spec.table_id,
            ]
            if record_id:
                args.extend(["--record-id", record_id])
            args.extend([*json_args, "--as", "user", "--format", "json"])
            return self.run(args)
        finally:
            temp_path.unlink(missing_ok=True)

    def batch_create(self, spec: TableSpec, fields: list[str], rows: list[list[Any]]) -> dict[str, Any]:
        json_args, temp_path = self.json_file_args({"fields": fields, "rows": rows})
        try:
            return self.run([
                "base", "+record-batch-create", "--base-token", spec.base_token,
                "--table-id", spec.table_id, *json_args, "--as", "user", "--format", "json",
            ])
        finally:
            temp_path.unlink(missing_ok=True)

    def batch_update(self, spec: TableSpec, record_ids: list[str], patch: dict[str, Any]) -> dict[str, Any]:
        if not record_ids or len(record_ids) > 200:
            raise LarkError("batch_update requires between 1 and 200 record IDs")
        json_args, temp_path = self.json_file_args({"record_id_list": record_ids, "patch": patch})
        try:
            return self.run([
                "base", "+record-batch-update", "--base-token", spec.base_token,
                "--table-id", spec.table_id, *json_args, "--as", "user", "--format", "json",
            ])
        finally:
            temp_path.unlink(missing_ok=True)

    def record_delete(self, spec: TableSpec, record_ids: list[str]) -> dict[str, Any]:
        if not record_ids:
            raise LarkError("record_delete requires at least one record ID")
        args = [
            "base",
            "+record-delete",
            "--base-token",
            spec.base_token,
            "--table-id",
            spec.table_id,
        ]
        for record_id in record_ids:
            args.extend(["--record-id", record_id])
        args.extend(["--yes", "--as", "user", "--format", "json"])
        return self.run(args)


class VaultIndex:
    def __init__(self) -> None:
        self.aliases: dict[str, dict[str, Path]] = {}
        self.by_record_id: dict[str, Path] = {}

    def ensure_table(self, table_id: str) -> None:
        if table_id in self.aliases:
            return
        spec = TABLE_ID_TO_SPEC.get(table_id)
        table_aliases: dict[str, Path] = {}
        if spec:
            for path in iter_notes(VAULT_ROOT / spec.directory):
                fields, _ = read_note(path)
                if fields.get("type") != spec.record_type:
                    continue
                table_aliases[path.stem] = path
                value = fields.get(spec.id_field)
                if value:
                    table_aliases[str(value)] = path
                record_id = str(fields.get("feishu_record_id", ""))
                if record_id:
                    self.by_record_id[record_id] = path
        self.aliases[table_id] = table_aliases

    def resolve(self, table_id: str, value: object) -> str:
        self.ensure_table(table_id)
        target = link_target(value)
        if not target:
            return ""
        path = self.aliases.get(table_id, {}).get(target)
        if not path:
            return ""
        fields, _ = read_note(path)
        return str(fields.get("feishu_record_id", ""))

    def local_link_for_record(self, record_id: str, table_id: str = "") -> str:
        if table_id:
            self.ensure_table(table_id)
        path = self.by_record_id.get(record_id)
        return f"[[{path.stem}]]" if path else ""


def live_schemas(client: LarkClient, specs: Iterable[TableSpec]) -> dict[str, dict[str, LiveField]]:
    return {spec.table_id: client.fields(spec) for spec in specs}


def convert_value(field: LiveField, value: object, index: VaultIndex) -> object | None:
    if value in (None, "", []):
        return None
    if field.field_type == "text":
        return ",".join(map(str, value)) if isinstance(value, list) else str(value)
    if field.field_type == "number":
        try:
            return float(value) if "." in str(value) else int(value)
        except (TypeError, ValueError):
            return None
    if field.field_type == "checkbox":
        if isinstance(value, bool):
            return value
        return str(value).lower() in {"true", "1", "yes"}
    if field.field_type == "datetime":
        return str(value)
    if field.field_type == "select":
        normalized = normalize_select_value(field.name, value)
        if field.options and normalized not in field.options:
            return None
        return normalized
    if field.field_type == "user":
        if isinstance(value, list) and all(isinstance(row, dict) and row.get("id") for row in value):
            return value
        return None
    if field.field_type == "link":
        values = value if isinstance(value, list) else [value]
        record_ids = [index.resolve(field.link_table, item) for item in values]
        return [{"id": record_id} for record_id in record_ids if record_id] or None
    return value


def extract_record_id(result: dict[str, Any]) -> str:
    data = result.get("data", {})
    record = data.get("record", data)
    record_id = str(record.get("record_id") or data.get("record_id") or "")
    if record_id:
        return record_id
    records = response_records(result)
    return str(records[0].get("record_id", "")) if records else ""


def extract_batch_ids(result: dict[str, Any]) -> list[str]:
    data = result.get("data", {})
    for key in ("record_id_list", "record_ids"):
        if isinstance(data.get(key), list):
            return [str(value) for value in data[key]]
    records = response_records(result)
    return [str(row.get("record_id", "")) for row in records]


def preview_for(fields: dict[str, Any], body: str) -> str:
    for name in ("original_text", "content", "description", "definition", "canonical_name", "element_value", "chapter_title"):
        if fields.get(name):
            return str(fields[name])[:1200]
    return body[:1200]


def review_preview(path: Path, fields: dict[str, Any], body: str) -> tuple[str, dict[str, Any]]:
    details = {
        key: value
        for key, value in fields.items()
        if key not in LOCAL_CONTROL_FIELDS
    }
    if fields.get("type") != "chapter":
        return preview_for(fields, body), details

    chapter_key = path.stem
    segments: list[tuple[int, str]] = []
    for segment_path in iter_notes(VAULT_ROOT / "04_segment"):
        segment_fields, _ = read_note(segment_path)
        if link_target(segment_fields.get("chapter_id")) != chapter_key:
            continue
        segments.append(
            (
                int(segment_fields.get("sequence_number", 0)),
                str(segment_fields.get("original_text", "")),
            )
        )
    segments.sort()
    first = segments[0][1][:450] if segments else ""
    last = segments[-1][1][-450:] if segments else ""
    title = str(fields.get("chapter_title", chapter_key))
    preview = (
        f"章节：{title}\n"
        f"Segment 数量：{len(segments)}\n"
        f"开头摘录：{first}\n"
        f"结尾摘录：{last}"
    )
    details["review_context"] = {
        "segment_count": len(segments),
        "opening_excerpt": first,
        "closing_excerpt": last,
    }
    return preview[:1200], details


def machine_review(
    fields: dict[str, Any],
    body: str,
    stage: str | None = None,
) -> tuple[str, str, str]:
    issues: list[str] = []
    preview = preview_for(fields, body)
    if not preview.strip():
        issues.append("缺少可审核内容")
    allowed = STAGE_ALLOWED_DISPATCH_STATUSES.get(
        stage or "",
        {"draft_ai", "revised", "pending_review"},
    )
    allowed = {*allowed, "machine_checking"}
    if fields.get("review_status") not in (None, "", *allowed):
        issues.append(f"本地状态为 {fields.get('review_status')}")
    status = "failed" if issues else "passed"
    confidence = "D" if issues else str(fields.get("base_confidence") or fields.get("confidence") or "B")
    if confidence not in {"S", "A", "B", "C", "D"}:
        confidence = "B"
    notes = "；".join(issues) if issues else "结构、必需内容和基础状态检查通过。"
    return status, confidence, notes


CONTEXT_LINK_DIRECTORIES = {
    "corpus_segment_id": "05_corpus_segment",
    "annotation_corpus_segment_id": "05_corpus_segment",
    "segment_id": "04_segment",
    "source_element_id": "06_element",
    "element_ids": "06_element",
    "annotation_chapter_id": "03_chapter",
    "source_ids": "01_source",
    "annotation_source_id": "01_source",
}


def _linked_context_note(
    fields: dict[str, Any],
    visited: set[Path],
) -> tuple[Path, dict[str, Any]] | None:
    for field_name, directory in CONTEXT_LINK_DIRECTORIES.items():
        raw = fields.get(field_name)
        values = raw if isinstance(raw, list) else [raw]
        for value in values:
            target = link_target(value)
            if not target:
                continue
            for candidate in (VAULT_ROOT / directory).rglob(f"{target}.md"):
                resolved = candidate.resolve()
                if resolved in visited:
                    continue
                linked_fields, _ = read_note(candidate)
                return candidate, linked_fields
    return None


def source_context(
    path: Path,
    fields: dict[str, Any],
    _visited: set[Path] | None = None,
) -> tuple[str, str, str, str, int | str]:
    visited = set(_visited or ())
    visited.add(path.resolve())
    source_id = link_target(fields.get("source_id"))
    chapter_id = link_target(fields.get("chapter_id"))
    record_type = str(fields.get("type", ""))
    path_parts = path.relative_to(VAULT_ROOT).parts
    inferred_source_key = next(
        (
            part
            for part in path_parts
            if any(profile["subdir"] == part for profile in SOURCE_PROFILES.values())
        ),
        "",
    )
    inferred_chapter_id = next(
        (part for part in path_parts if part.startswith("ch_")),
        "",
    )
    source_id = source_id or inferred_source_key
    chapter_id = chapter_id or inferred_chapter_id
    if record_type == "source" and not source_id:
        source_id = path.stem
    if record_type == "chapter" and not chapter_id:
        chapter_id = path.stem
    source_name = source_id
    chapter_title = chapter_id
    chapter_number: int | str = ""
    if record_type == "source":
        source_name = str(fields.get("title", source_id))
    if record_type == "chapter":
        chapter_title = str(fields.get("chapter_title", chapter_id))
        chapter_number = fields.get("chapter_number", "")
    if source_id:
        source_path = VAULT_ROOT / "01_source" / f"{source_id}.md"
        if source_path.exists():
            source_fields, _ = read_note(source_path)
            source_name = str(source_fields.get("title", source_id))
    if chapter_id:
        candidates = list((VAULT_ROOT / "03_chapter").rglob(f"{chapter_id}.md"))
        if candidates:
            chapter_fields, _ = read_note(candidates[0])
            chapter_title = str(chapter_fields.get("chapter_title", chapter_id))
            chapter_number = chapter_fields.get("chapter_number", "")
    if source_id:
        source_name = next(
            (
                title
                for title, profile in SOURCE_PROFILES.items()
                if profile["subdir"] == source_id
            ),
            source_name,
        )
    if not source_id or not chapter_id:
        linked = _linked_context_note(fields, visited)
        if linked:
            linked_context = source_context(linked[0], linked[1], visited)
            source_id = source_id or linked_context[0]
            source_name = source_name or linked_context[1]
            chapter_id = chapter_id or linked_context[2]
            chapter_title = chapter_title or linked_context[3]
            chapter_number = chapter_number or linked_context[4]
    return source_id, source_name, chapter_id, chapter_title, chapter_number


def review_record(
    path: Path,
    spec: TableSpec,
    batch_id: str,
    stage_override: str | None = None,
) -> tuple[dict[str, Any], str]:
    fields, body = read_note(path)
    object_type = spec.record_type
    _, stage, layer = REVIEWABLE_TYPES[object_type]
    preview, details = review_preview(path, fields, body)
    status, confidence, notes = machine_review(fields, body, stage_override or stage)
    digest = content_hash(fields, body, REVIEW_HASH_IGNORED)
    source_id, source_name, chapter_id, chapter_title, chapter_number = source_context(path, fields)
    queue_id = "rq_" + content_hash({"type": object_type, "path": str(path.relative_to(VAULT_ROOT))}, "")[:20]
    payload = {
        "queue_id": queue_id,
        "object_type": object_type,
        "object_title": str(fields.get(spec.id_field) or fields.get("canonical_name") or fields.get("chapter_title") or path.stem),
        "object_id": str(fields.get(spec.id_field) or path.stem),
        "content_preview": preview,
        "detail_payload": json.dumps(details, ensure_ascii=False, sort_keys=True),
        "machine_review_notes": notes,
        "machine_review_status": status,
        "machine_review_confidence": confidence,
        "machine_review_model": "gigahistoria-rule-review-v3",
        "machine_review_date": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "pipeline_stage": stage_override or stage,
        "data_layer": layer,
        "base_confidence": fields.get("base_confidence") or fields.get("confidence") or "",
        "source_name": source_name,
        "source_id": source_id,
        "source_path": str(path.relative_to(VAULT_ROOT)),
        "chapter_title": chapter_title,
        "chapter_id": chapter_id,
        "chapter_number": chapter_number,
        "batch_id": batch_id,
        "content_version": fields.get("content_version", "1"),
        "content_hash": digest,
        "pushed_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "local_apply_status": "pending",
    }
    return {key: value for key, value in payload.items() if value not in (None, "")}, digest


def unwrap_cell(value: Any) -> Any:
    if isinstance(value, list) and len(value) == 1:
        return unwrap_cell(value[0])
    if isinstance(value, dict):
        for key in ("text", "value", "name"):
            if key in value:
                return value[key]
    return value


def schema_summary(client: LarkClient) -> int:
    total = 0
    for key, spec in REVIEW_TABLES.items():
        count = len(client.fields(spec))
        total += count
        print(f"{key}: {count} fields")
    print(f"TOTAL: {total} fields")
    expected = 38 + 21 + 17
    return 0 if total == expected else 1


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    schema_parser = sub.add_parser("schema", help="Read and summarize the live Review Base schema.")
    schema_parser.set_defaults(handler=lambda client, args: schema_summary(client))

    args = parser.parse_args()
    try:
        raise SystemExit(args.handler(LarkClient(), args))
    except LarkError as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
