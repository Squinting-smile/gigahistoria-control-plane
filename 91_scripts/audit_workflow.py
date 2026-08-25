"""Capture reproducible local and Feishu workflow snapshots."""

from __future__ import annotations

import json
import sqlite3
from collections import Counter, defaultdict
from datetime import datetime
from typing import Any

from settings import CONTROL_ROOT, EXPECTED_FIELD_NAMES, REVIEW_TABLES, VAULT_ROOT
from review_platform import create_review_client
from vault_io import iter_notes, read_note, sha256_file


DATA_DIRECTORIES = [f"{index:02d}_" for index in range(16)]


def _is_empty(value: Any) -> bool:
    return value is None or value == "" or value == []


def _control_db_counts() -> dict[str, int]:
    path = CONTROL_ROOT / "control.db"
    if not path.exists():
        return {}
    result: dict[str, int] = {}
    with sqlite3.connect(path) as connection:
        tables = [
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        ]
        for table in tables:
            result[table] = int(
                connection.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
            )
    return result


def _lock_state() -> dict[str, Any]:
    path = CONTROL_ROOT / "locks" / "workflow.lock"
    if not path.exists():
        return {"present": False}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        payload = {}
    return {
        "present": True,
        "pid": payload.get("pid"),
        "owner_token_present": bool(payload.get("owner_token")),
        "created_at": payload.get("created_at"),
    }


def _local_snapshot() -> dict[str, Any]:
    files: dict[str, str] = {}
    object_counts: Counter[str] = Counter()
    status_counts: dict[str, Counter[str]] = defaultdict(Counter)
    missing_fields: dict[str, Counter[str]] = defaultdict(Counter)
    empty_fields: dict[str, Counter[str]] = defaultdict(Counter)
    for child in sorted(VAULT_ROOT.iterdir()):
        if not child.is_dir() or not any(child.name.startswith(prefix) for prefix in DATA_DIRECTORIES):
            continue
        for path in iter_notes(child):
            relative = path.relative_to(VAULT_ROOT).as_posix()
            files[relative] = sha256_file(path)
            fields, _body = read_note(path)
            record_type = str(fields.get("type", "unknown"))
            object_counts[record_type] += 1
            status_counts[record_type][str(fields.get("review_status", "(none)"))] += 1
            for name in EXPECTED_FIELD_NAMES.get(record_type, set()):
                if name not in fields:
                    missing_fields[record_type][name] += 1
                elif _is_empty(fields.get(name)):
                    empty_fields[record_type][name] += 1
    return {
        "files": files,
        "object_counts": dict(object_counts),
        "review_status_counts": {
            key: dict(value) for key, value in status_counts.items()
        },
        "missing_fields": {
            key: dict(value) for key, value in missing_fields.items() if value
        },
        "empty_fields": {
            key: dict(value) for key, value in empty_fields.items() if value
        },
    }


def _previous_snapshot(run_id: str, step: str) -> dict[str, Any] | None:
    root = CONTROL_ROOT / "run_audits" / run_id / "snapshots"
    candidates = sorted(path for path in root.glob("*.json") if path.stem < step)
    if not candidates:
        return None
    return json.loads(candidates[-1].read_text(encoding="utf-8"))


def _file_delta(previous: dict[str, Any] | None, current: dict[str, Any]) -> dict[str, int]:
    before = (previous or {}).get("local", {}).get("files", {})
    after = current["files"]
    return {
        "created": len(set(after) - set(before)),
        "deleted": len(set(before) - set(after)),
        "changed": sum(
            before[path] != after[path] for path in set(before) & set(after)
        ),
        "unchanged": sum(
            before[path] == after[path] for path in set(before) & set(after)
        ),
    }


def capture_snapshot(
    run_id: str,
    step: str,
    operation: str,
    command: str,
    include_feishu: bool = False,
    note: str = "",
) -> dict[str, Any]:
    if not run_id.strip() or not step.strip():
        raise RuntimeError("Audit snapshot requires run_id and step")
    local = _local_snapshot()
    previous = _previous_snapshot(run_id, step)
    feishu: dict[str, Any] = {}
    if include_feishu:
        client = create_review_client()
        for name, spec in REVIEW_TABLES.items():
            rows = client.record_list(spec)
            feishu[name] = {
                "records": len(rows),
                "record_ids": [str(row.get("record_id", "")) for row in rows],
            }
    payload = {
        "schema": "gigahistoria.run_audit_snapshot",
        "schema_version": 1,
        "run_id": run_id,
        "step": step,
        "operation": operation,
        "command": command,
        "note": note,
        "captured_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "local": local,
        "delta_from_previous": _file_delta(previous, local),
        "control_db": _control_db_counts(),
        "workflow_lock": _lock_state(),
        "feishu": feishu,
    }
    output = CONTROL_ROOT / "run_audits" / run_id / "snapshots" / f"{step}.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    temp = output.with_suffix(".tmp")
    temp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    temp.replace(output)
    return {
        "snapshot": output.relative_to(VAULT_ROOT).as_posix(),
        "files": len(local["files"]),
        "objects": sum(local["object_counts"].values()),
        "missing_field_types": len(local["missing_fields"]),
        "empty_field_types": len(local["empty_fields"]),
        "feishu_records": sum(row["records"] for row in feishu.values()),
        **payload["delta_from_previous"],
    }
