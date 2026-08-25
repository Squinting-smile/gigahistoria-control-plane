"""Read-only compatibility inspection for an existing Gigahistoria database."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
from typing import Any

from settings import (
    ALL_TABLES,
    APP_VERSION,
    SCHEMA_VERSION,
    VAULT_ROOT,
)
from validate_assets import local_schemas, validate_note
from vault_io import iter_notes, read_note


CORE_DIRECTORIES = ("raw", "01_source", "03_chapter", "04_segment")
SQLITE_SNAPSHOT_ATTEMPTS = 3


def _check(name: str, status: str, detail: str, **data: Any) -> dict[str, Any]:
    return {"name": name, "status": status, "detail": detail, **data}


def _pid_active(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except (OSError, ProcessLookupError, PermissionError):
        return False
    return True


def _sqlite_source_signature(database_path: Path) -> tuple[tuple[str, int, int], ...]:
    paths = (database_path, Path(f"{database_path}-wal"))
    signature = []
    for path in paths:
        try:
            stat = path.stat()
        except FileNotFoundError:
            signature.append((path.name, -1, -1))
        else:
            signature.append((path.name, stat.st_size, stat.st_mtime_ns))
    return tuple(signature)


def _copy_stable_sqlite_snapshot(database_path: Path, target_root: Path) -> Path:
    """Copy the database and WAL without opening SQLite files in the source directory."""
    target = target_root / database_path.name
    source_paths = (database_path, Path(f"{database_path}-wal"))
    for _attempt in range(SQLITE_SNAPSHOT_ATTEMPTS):
        before = _sqlite_source_signature(database_path)
        for path in target_root.iterdir():
            if path.is_file():
                path.unlink()
        try:
            for source in source_paths:
                if source.is_file():
                    suffix = source.name[len(database_path.name):]
                    shutil.copyfile(source, target_root / f"{target.name}{suffix}")
        except OSError:
            continue
        if before == _sqlite_source_signature(database_path):
            return target
    raise RuntimeError("控制数据库持续变化，无法取得稳定的只读检查快照")


def inspect_database(home: Path = VAULT_ROOT) -> dict[str, Any]:
    root = home.expanduser().resolve()
    checks: list[dict[str, Any]] = []
    errors: list[str] = []
    warnings: list[str] = []
    stats = {"notes": 0, "invalid_notes": 0, "duplicate_ids": 0}

    if not root.is_dir():
        message = f"数据库目录不存在：{root}"
        return {
            "schema": "gigahistoria.doctor_report",
            "report_version": 1,
            "read_only": True,
            "home": str(root),
            "app_schema_version": SCHEMA_VERSION,
            "app_version": APP_VERSION,
            "compatible": False,
            "status": "incompatible",
            "checks": [_check("home", "error", message)],
            "errors": [message],
            "warnings": [],
            "stats": stats,
        }

    missing_core = [name for name in CORE_DIRECTORIES if not (root / name).is_dir()]
    if missing_core:
        message = "缺少核心目录：" + ", ".join(missing_core)
        errors.append(message)
        checks.append(_check("layout", "error", message, missing=missing_core))
    else:
        checks.append(_check("layout", "ok", "核心数据库目录存在"))

    optional = sorted(
        {
            spec.directory for spec in ALL_TABLES.values()
        } - set(CORE_DIRECTORIES)
    )
    missing_optional = [name for name in optional if not (root / name).is_dir()]
    if missing_optional:
        message = "缺少可由布局初始化补齐的目录：" + ", ".join(missing_optional)
        warnings.append(message)
        checks.append(
            _check("optional_layout", "warning", message, missing=missing_optional)
        )
    else:
        checks.append(_check("optional_layout", "ok", "业务对象目录完整"))

    schemas = local_schemas()
    schema_versions: set[str] = set()
    invalid_examples: list[dict[str, str]] = []
    for spec in ALL_TABLES.values():
        seen: dict[str, Path] = {}
        for path in iter_notes(root / spec.directory):
            fields, _body = read_note(path)
            if fields.get("type") != spec.record_type:
                continue
            stats["notes"] += 1
            version = str(fields.get("schema_version", "")).strip()
            if version:
                schema_versions.add(version)
            note_errors, changed = validate_note(
                path, spec.record_type, schemas[spec.table_id], False
            )
            if changed:
                note_errors.append("只读检查意外请求了修改")
            local_id = str(fields.get(spec.id_field, "")).strip()
            if local_id and local_id in seen:
                stats["duplicate_ids"] += 1
                note_errors.append(
                    f"duplicate {spec.id_field}={local_id}; first={seen[local_id]}"
                )
            elif local_id:
                seen[local_id] = path
            if note_errors:
                stats["invalid_notes"] += 1
                if len(invalid_examples) < 50:
                    invalid_examples.append({
                        "path": path.relative_to(root).as_posix(),
                        "error": "; ".join(note_errors),
                    })

    unsupported_versions = sorted(schema_versions - {SCHEMA_VERSION})
    if unsupported_versions:
        message = "存在不受当前程序支持的 Schema：" + ", ".join(unsupported_versions)
        errors.append(message)
        checks.append(_check("schema_version", "error", message))
    else:
        detail = (
            f"Schema 与程序兼容：{SCHEMA_VERSION}"
            if schema_versions
            else "数据库尚无声明 Schema 版本的对象"
        )
        checks.append(_check("schema_version", "ok", detail))

    if stats["invalid_notes"]:
        message = f"发现 {stats['invalid_notes']} 个字段合同或主键异常对象"
        errors.append(message)
        checks.append(
            _check("field_contract", "error", message, examples=invalid_examples)
        )
    else:
        checks.append(
            _check("field_contract", "ok", f"已只读检查 {stats['notes']} 个对象")
        )

    control_root = root / ".gigahistoria"
    if not control_root.is_dir():
        message = "缺少 .gigahistoria 控制目录；首次写入前需要显式初始化"
        warnings.append(message)
        checks.append(_check("control_root", "warning", message))
    else:
        checks.append(_check("control_root", "ok", "控制目录存在"))

    database_path = control_root / "control.db"
    if database_path.is_file():
        try:
            with tempfile.TemporaryDirectory(prefix="gigahistoria-doctor-") as temp_dir:
                snapshot_path = _copy_stable_sqlite_snapshot(
                    database_path,
                    Path(temp_dir),
                )
                connection = sqlite3.connect(snapshot_path)
                try:
                    quick_check = str(
                        connection.execute("PRAGMA quick_check").fetchone()[0]
                    )
                    migration_table = connection.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
                    ).fetchone()
                    control_version = int(
                        connection.execute(
                            "SELECT COALESCE(MAX(version), 0) FROM schema_migrations"
                        ).fetchone()[0]
                    ) if migration_table else 0
                finally:
                    connection.close()
            if quick_check != "ok":
                raise sqlite3.DatabaseError(quick_check)
            checks.append(
                _check("control_db", "ok", "SQLite 临时快照 quick_check=ok")
            )
            from app.control_store import CONTROL_SCHEMA_VERSION

            if control_version > CONTROL_SCHEMA_VERSION:
                message = (
                    f"控制库版本 {control_version} 高于程序支持版本 "
                    f"{CONTROL_SCHEMA_VERSION}"
                )
                errors.append(message)
                checks.append(_check("control_schema", "error", message))
            elif control_version < CONTROL_SCHEMA_VERSION:
                message = (
                    f"控制库将在启动时从 v{control_version} 备份并迁移到 "
                    f"v{CONTROL_SCHEMA_VERSION}"
                )
                warnings.append(message)
                checks.append(_check("control_schema", "warning", message))
            else:
                checks.append(
                    _check("control_schema", "ok", f"控制库版本 v{control_version}")
                )
        except (OSError, RuntimeError, sqlite3.Error) as exc:
            message = f"控制数据库只读检查失败：{exc}"
            errors.append(message)
            checks.append(_check("control_db", "error", message))
    else:
        message = "未发现 control.db；操作台首次启动会新建作业控制库"
        warnings.append(message)
        checks.append(_check("control_db", "warning", message))

    lock_path = control_root / "locks" / "workflow.lock"
    if lock_path.is_file():
        try:
            lock = json.loads(lock_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            lock = {}
        pid = int(lock.get("pid", 0) or 0)
        if _pid_active(pid):
            message = f"数据库正被进程 {pid} 持有工作流锁"
            errors.append(message)
            checks.append(_check("workflow_lock", "error", message, pid=pid))
        else:
            message = "检测到陈旧或不可识别的工作流锁；写入前需人工核实"
            warnings.append(message)
            checks.append(_check("workflow_lock", "warning", message, pid=pid))
    else:
        checks.append(_check("workflow_lock", "ok", "当前没有工作流锁"))

    if not os.access(root, os.R_OK):
        message = "当前用户没有数据库读取权限"
        errors.append(message)
        checks.append(_check("permissions", "error", message))
    elif not os.access(root, os.W_OK):
        message = "数据库可读但不可写；平台将只能进行检查和浏览"
        warnings.append(message)
        checks.append(_check("permissions", "warning", message))
    else:
        checks.append(_check("permissions", "ok", "当前用户具有读写权限"))

    compatible = not errors
    return {
        "schema": "gigahistoria.doctor_report",
        "report_version": 1,
        "read_only": True,
        "home": str(root),
        "app_schema_version": SCHEMA_VERSION,
        "app_version": APP_VERSION,
        "database_schema_versions": sorted(schema_versions),
        "compatible": compatible,
        "status": "compatible_with_warnings" if compatible and warnings else (
            "compatible" if compatible else "incompatible"
        ),
        "checks": checks,
        "errors": errors,
        "warnings": warnings,
        "stats": stats,
    }


def render_report(report: dict[str, Any]) -> str:
    lines = [
        f"Gigahistoria Doctor: {report['status']}",
        f"Database: {report['home']}",
        f"Read-only: {str(report['read_only']).lower()}",
    ]
    for row in report["checks"]:
        lines.append(f"[{str(row['status']).upper()}] {row['name']}: {row['detail']}")
    return "\n".join(lines)
