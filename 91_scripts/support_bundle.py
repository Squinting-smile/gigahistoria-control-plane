"""Create a redacted support bundle without source text or credentials."""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import platform
import sqlite3
import sys
import zipfile
from typing import Any

from doctor_workflow import inspect_database
from model_library import library_state
from settings import APP_VERSION, CONTROL_ROOT, SCHEMA_VERSION, VAULT_ROOT


def _destination(value: str, *, create: bool = False) -> Path:
    root = Path(value).expanduser().resolve()
    current = VAULT_ROOT.resolve()
    if root == current or current in root.parents or root in current.parents:
        raise ValueError("诊断包目录必须位于当前数据库目录之外")
    if create:
        root.mkdir(parents=True, exist_ok=True)
    return root


def _directory_summary() -> dict[str, dict[str, int]]:
    result: dict[str, dict[str, int]] = {}
    for directory in sorted(path for path in VAULT_ROOT.iterdir() if path.is_dir()):
        files = [path for path in directory.rglob("*") if path.is_file()]
        result[directory.name] = {
            "files": len(files),
            "bytes": sum(path.stat().st_size for path in files),
        }
    return result


def _control_schema() -> dict[str, Any]:
    path = CONTROL_ROOT / "control.db"
    if not path.is_file():
        return {"exists": False, "schema_version": 0, "migrations": []}
    connection = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    try:
        version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        table = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
        ).fetchone()
        migrations = []
        if table:
            migrations = [
                {"version": row[0], "applied_at": row[1]}
                for row in connection.execute(
                    "SELECT version, applied_at FROM schema_migrations ORDER BY version"
                )
            ]
        return {"exists": True, "schema_version": version, "migrations": migrations}
    finally:
        connection.close()


def _audit_summary() -> dict[str, Any]:
    paths: Counter[str] = Counter()
    statuses: Counter[str] = Counter()
    methods: Counter[str] = Counter()
    total = 0
    for audit in [CONTROL_ROOT / "remote_access_audit.jsonl", *(CONTROL_ROOT.glob("remote_access_audit.jsonl.*"))]:
        if not audit.is_file():
            continue
        for line in audit.read_text(encoding="utf-8", errors="replace").splitlines()[-5000:]:
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            total += 1
            paths[str(row.get("path") or "unknown")] += 1
            statuses[str(row.get("status_code") or "unknown")] += 1
            methods[str(row.get("method") or "unknown")] += 1
    return {"events_sampled": total, "paths": dict(paths), "statuses": dict(statuses), "methods": dict(methods)}


def preview_support_bundle(destination_root: str) -> dict[str, Any]:
    root = _destination(destination_root)
    return {
        "can_execute": True,
        "destination_root": str(root),
        "object_count": 1,
        "contains_source_text": False,
        "contains_credentials": False,
        "impact_unit": "个脱敏诊断包",
    }


def create_support_bundle(destination_root: str) -> dict[str, Any]:
    root = _destination(destination_root, create=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    output = root / f"Gigahistoria-support-{stamp}.zip"
    suffix = 1
    while output.exists():
        output = root / f"Gigahistoria-support-{stamp}-{suffix}.zip"
        suffix += 1
    doctor = inspect_database(VAULT_ROOT)
    models = library_state()
    payloads = {
        "environment.json": {
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "app_version": APP_VERSION,
            "schema_version": SCHEMA_VERSION,
            "python": sys.version,
            "platform": platform.platform(),
            "database_root_name": VAULT_ROOT.name,
            "frozen": bool(getattr(sys, "frozen", False)),
        },
        "doctor.json": doctor,
        "directory-summary.json": _directory_summary(),
        "control-schema.json": _control_schema(),
        "access-audit-summary.json": _audit_summary(),
        "model-summary.json": {
            "profile_count": len(models.get("profiles") or []),
            "workflows": sorted((models.get("bindings") or {}).keys()),
            "configured_bindings": {
                workflow: sum(bool(value) for value in slots.values())
                for workflow, slots in (models.get("bindings") or {}).items()
            },
        },
    }
    with zipfile.ZipFile(output, "x", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, value in payloads.items():
            archive.writestr(name, json.dumps(value, ensure_ascii=False, indent=2) + "\n")
    return {
        "support_bundle": str(output),
        "files": sorted(payloads),
        "contains_source_text": False,
        "contains_credentials": False,
    }


__all__ = ["create_support_bundle", "preview_support_bundle"]
