"""Verified database backups and restore-to-copy operations."""

from __future__ import annotations

from datetime import datetime, timezone
from contextlib import closing
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
from typing import Any, Iterable

from doctor_workflow import inspect_database
from settings import APP_VERSION, VAULT_ROOT


MANIFEST_NAME = "gigahistoria-backup.json"
EXCLUDED_PARTS = {
    ".gigahistoria/locks",
    ".gigahistoria/task_transactions",
    ".gigahistoria/audit_snapshots",
}
EXCLUDED_NAMES = {"console.lock", "console.json", "control.db-wal", "control.db-shm"}


def _relative_files(root: Path) -> Iterable[tuple[Path, str]]:
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        relative = path.relative_to(root).as_posix()
        if path.name in EXCLUDED_NAMES:
            continue
        if any(relative == prefix or relative.startswith(prefix + "/") for prefix in EXCLUDED_PARTS):
            continue
        yield path, relative


def _relative_dirs(root: Path) -> list[str]:
    result: list[str] = []
    for path in sorted(root.rglob("*")):
        if not path.is_dir() or path.is_symlink():
            continue
        relative = path.relative_to(root).as_posix()
        if any(relative == prefix or relative.startswith(prefix + "/") for prefix in EXCLUDED_PARTS):
            continue
        result.append(relative)
    return result


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _safe_relative(value: object) -> str:
    text = str(value or "").replace("\\", "/").strip("/")
    candidate = Path(text)
    if not text or candidate.is_absolute() or any(part in {"", ".", ".."} for part in candidate.parts):
        raise ValueError("备份清单包含不安全路径")
    return candidate.as_posix()


def _inventory(root: Path, *, skip_control_db: bool = True) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for path, relative in _relative_files(root):
        if skip_control_db and relative == ".gigahistoria/control.db":
            continue
        stat = path.stat()
        result[relative] = {"size": stat.st_size, "sha256": _sha256(path)}
    return result


def _safe_destination(destination_root: str, source: Path, *, create: bool = False) -> Path:
    root = Path(destination_root).expanduser().resolve()
    source = source.resolve()
    if root == source or source in root.parents or root in source.parents:
        raise ValueError("备份目录必须位于当前数据库目录之外")
    if create:
        root.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    target = root / f"{source.name}-backup-{stamp}"
    suffix = 1
    while target.exists() or target.with_name(target.name + ".partial").exists():
        target = root / f"{source.name}-backup-{stamp}-{suffix}"
        suffix += 1
    return target


def preview_backup(destination_root: str, source: Path = VAULT_ROOT) -> dict[str, Any]:
    target = _safe_destination(destination_root, source)
    files = list(_relative_files(source))
    return {
        "can_execute": True,
        "source": str(source.resolve()),
        "destination": str(target),
        "file_count": len(files),
        "bytes": sum(path.stat().st_size for path, _ in files),
        "impact_unit": "个文件将写入独立备份副本",
    }


def create_backup(destination_root: str, source: Path = VAULT_ROOT) -> dict[str, Any]:
    source = source.resolve()
    target = _safe_destination(destination_root, source, create=True)
    partial = target.with_name(target.name + ".partial")
    partial.mkdir(parents=True)
    try:
        before = _inventory(source)
        directories = _relative_dirs(source)
        for relative in directories:
            (partial / relative).mkdir(parents=True, exist_ok=True)
        for path, relative in _relative_files(source):
            destination = partial / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            if relative == ".gigahistoria/control.db":
                with closing(sqlite3.connect(path)) as source_db, closing(sqlite3.connect(destination)) as copy_db:
                    source_db.backup(copy_db)
            else:
                shutil.copy2(path, destination)
        after = _inventory(source)
        if before != after:
            raise RuntimeError("备份期间业务文件发生变化，请等待当前作业完成后重试")
        files = _inventory(partial, skip_control_db=False)
        manifest = {
            "schema": "gigahistoria.database_backup",
            "version": 1,
            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "app_version": APP_VERSION,
            "source_name": source.name,
            "file_count": len(files),
            "bytes": sum(item["size"] for item in files.values()),
            "files": files,
            "directories": directories,
        }
        (partial / MANIFEST_NAME).write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        partial.replace(target)
        return {"backup_path": str(target), **{key: manifest[key] for key in ("file_count", "bytes", "created_at")}}
    except Exception:
        shutil.rmtree(partial, ignore_errors=True)
        raise


def _read_manifest(backup_path: str) -> tuple[Path, dict[str, Any]]:
    root = Path(backup_path).expanduser().resolve()
    path = root / MANIFEST_NAME
    if not path.is_file():
        raise ValueError(f"备份清单不存在：{path}")
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    if value.get("schema") != "gigahistoria.database_backup" or value.get("version") != 1:
        raise ValueError("备份清单格式不受支持")
    return root, value


def verify_backup(backup_path: str) -> dict[str, Any]:
    root, manifest = _read_manifest(backup_path)
    raw_expected = manifest.get("files") if isinstance(manifest.get("files"), dict) else {}
    expected = {_safe_relative(name): value for name, value in raw_expected.items()}
    actual = _inventory(root, skip_control_db=False)
    expected_directories = set(_safe_relative(item) for item in manifest.get("directories") or [])
    missing_directories = sorted(name for name in expected_directories if not (root / name).is_dir())
    missing = sorted(set(expected) - set(actual))
    extra = sorted(set(actual) - set(expected) - {MANIFEST_NAME})
    changed = sorted(name for name in set(expected) & set(actual) if expected[name] != actual[name])
    return {
        "valid": not (missing or extra or changed or missing_directories),
        "backup_path": str(root),
        "file_count": len(expected),
        "missing": missing,
        "extra": extra,
        "changed": changed,
        "missing_directories": missing_directories,
    }


def preview_restore(backup_path: str, destination: str) -> dict[str, Any]:
    verification = verify_backup(backup_path)
    source = Path(verification["backup_path"])
    target = Path(destination).expanduser().resolve()
    if target.exists():
        raise ValueError("恢复目标必须是尚不存在的新目录")
    if not verification["valid"]:
        raise ValueError("备份完整性校验失败")
    current = VAULT_ROOT.resolve()
    if source == target or source in target.parents or target in source.parents:
        raise ValueError("恢复目标必须位于备份目录之外")
    if current == target or current in target.parents or target in current.parents:
        raise ValueError("恢复目标必须位于当前数据库目录之外")
    return {
        "can_execute": True,
        "backup_path": verification["backup_path"],
        "destination": str(target),
        "file_count": verification["file_count"],
        "impact_unit": "个文件将恢复到新数据库副本",
    }


def restore_to_copy(backup_path: str, destination: str) -> dict[str, Any]:
    preview = preview_restore(backup_path, destination)
    source = Path(preview["backup_path"])
    target = Path(preview["destination"])
    partial = target.with_name(target.name + ".partial")
    if partial.exists():
        raise ValueError("恢复临时目录已存在，请先人工核查后移除")
    partial.mkdir(parents=True)
    try:
        _root, manifest = _read_manifest(backup_path)
        for relative in manifest.get("directories") or []:
            (partial / _safe_relative(relative)).mkdir(parents=True, exist_ok=True)
        for path, relative in _relative_files(source):
            if relative == MANIFEST_NAME:
                continue
            destination_path = partial / relative
            destination_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, destination_path)
        report = inspect_database(partial)
        if not report.get("compatible"):
            raise RuntimeError("恢复副本未通过 Doctor：" + "；".join(report.get("errors") or []))
        partial.replace(target)
        return {
            "restored_path": str(target),
            "file_count": preview["file_count"],
            "doctor_status": report.get("status"),
            "restart_required": True,
        }
    except Exception:
        shutil.rmtree(partial, ignore_errors=True)
        raise


__all__ = ["create_backup", "preview_backup", "preview_restore", "restore_to_copy", "verify_backup"]
