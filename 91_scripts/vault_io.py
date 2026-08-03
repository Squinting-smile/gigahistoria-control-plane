"""Small dependency-free helpers for Obsidian frontmatter and local links."""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable


def replace_with_retry(
    temp: Path,
    target: Path,
    attempts: int = 8,
    initial_delay: float = 0.05,
) -> None:
    for attempt in range(attempts):
        try:
            temp.replace(target)
            return
        except PermissionError:
            if attempt + 1 == attempts:
                raise
            time.sleep(initial_delay * (2 ** attempt))


def read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8-sig")


def parse_scalar(value: str) -> Any:
    value = value.strip()
    if value == "":
        return ""
    if value.startswith('"') and value.endswith('"'):
        try:
            parsed_string = json.loads(value)
            if isinstance(parsed_string, str):
                return parsed_string
        except json.JSONDecodeError:
            pass
    lower = value.lower()
    if lower in {"null", "none", "~"}:
        return None
    if lower == "true":
        return True
    if lower == "false":
        return False
    if value.startswith("[") and value.endswith("]"):
        try:
            parsed = json.loads(value)
            if isinstance(parsed, list):
                return parsed
        except json.JSONDecodeError:
            pass
        inner = value[1:-1].strip()
        if not inner:
            return []
        return [item.strip().strip('"').strip("'") for item in inner.split(",")]
    if re.fullmatch(r"-?\d+", value):
        return int(value)
    if re.fullmatch(r"-?\d+\.\d+", value):
        return float(value)
    return value.strip('"').strip("'")


def parse_frontmatter(content: str) -> tuple[dict[str, Any], str]:
    lines = content.lstrip("\ufeff").splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, content
    closing = next((i for i, line in enumerate(lines[1:], 1) if line.strip() == "---"), None)
    if closing is None:
        return {}, content

    fields: dict[str, Any] = {}
    yaml_lines = lines[1:closing]
    i = 0
    while i < len(yaml_lines):
        line = yaml_lines[i]
        if not line.strip() or line.lstrip().startswith("#") or ":" not in line:
            i += 1
            continue
        key, value = line.split(":", 1)
        key = key.strip()
        value = value.strip()
        if value in {"|", ">"}:
            block: list[str] = []
            i += 1
            while i < len(yaml_lines):
                next_line = yaml_lines[i]
                if next_line and not next_line.startswith((" ", "\t")) and ":" in next_line:
                    break
                block.append(next_line[2:] if next_line.startswith("  ") else next_line.strip())
                i += 1
            fields[key] = "\n".join(block).strip()
            continue
        fields[key] = parse_scalar(value)
        i += 1
    return fields, "\n".join(lines[closing + 1 :]).lstrip("\n")


def read_note(path: Path) -> tuple[dict[str, Any], str]:
    return parse_frontmatter(read_text(path))


def yaml_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list):
        return json.dumps(value, ensure_ascii=False)
    text = str(value)
    if text.lower() in {"null", "none", "~"}:
        return json.dumps(text, ensure_ascii=False)
    if "\n" in text:
        return "|\n" + "\n".join(f"  {line}" for line in text.splitlines())
    if text == "" or text.strip() != text or any(char in text for char in ":#[]{}"):
        return json.dumps(text, ensure_ascii=False)
    return text


def write_note(path: Path, fields: dict[str, Any], body: str, dry_run: bool = False) -> None:
    lines = ["---"]
    for key, value in fields.items():
        lines.append(f"{key}: {yaml_value(value)}")
    lines.extend(["---", "", body.rstrip(), ""])
    if dry_run:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text("\n".join(lines), encoding="utf-8")
    replace_with_retry(temp, path)


def iter_notes(directory: Path) -> Iterable[Path]:
    if not directory.exists():
        return []
    return (path for path in sorted(directory.rglob("*.md")) if not path.name.startswith("_"))


def clear_notes(directory: Path, recursive: bool = True) -> None:
    if not directory.exists():
        return
    pattern = "**/*.md" if recursive else "*.md"
    for path in directory.glob(pattern):
        if path.is_file() and not path.name.startswith("_"):
            path.unlink()


def note_link(path_or_stem: Path | str) -> str:
    stem = path_or_stem.stem if isinstance(path_or_stem, Path) else str(path_or_stem)
    return f"[[{stem}]]"


def link_target(value: object) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    if text.startswith("[[") and text.endswith("]]" ):
        text = text[2:-2]
    return text.split("|", 1)[0].strip()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def content_hash(fields: dict[str, Any], body: str, ignored: set[str] | None = None) -> str:
    ignored = ignored or set()
    payload = {key: value for key, value in fields.items() if key not in ignored}
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n" + body
    return sha256_text(raw)


PROTECTED_REVIEW_STATUSES = {
    "pending_review",
    "approved",
    "rejected",
    "needs_revision",
    "revised",
    "published",
}
GENERATED_PRESERVE_FIELDS = {
    "review_status",
    "content_version",
    "feishu_record_id",
    "last_sync",
    "adjustment_reason",
    "client_delivery_status",
    "active_assessment_id",
    "review_comments",
    "human_decision",
    "review_sync_status",
    "reviewer",
    "reviewed_at",
    "decision_pulled_at",
    "stage_review_statuses",
    "object_previous_review_status",
    "review_queue_record_id",
    "review_queue_hash",
}
GENERATED_COMPARE_IGNORED = GENERATED_PRESERVE_FIELDS | {
    "created_at",
    "updated_at",
}


def generated_write_note(
    path: Path,
    fields: dict[str, Any],
    body: str,
    dry_run: bool = False,
    force: bool = False,
) -> str:
    """Write generated content without silently replacing reviewed data."""
    body = body.rstrip()
    if not path.exists():
        write_note(path, fields, body, dry_run)
        return "created"

    existing_fields, existing_body = read_note(path)
    merged = dict(fields)
    for name in GENERATED_PRESERVE_FIELDS:
        if name in existing_fields:
            merged[name] = existing_fields[name]

    old_hash = content_hash(existing_fields, existing_body, GENERATED_COMPARE_IGNORED)
    new_hash = content_hash(merged, body, GENERATED_COMPARE_IGNORED)
    protected = str(existing_fields.get("review_status", "")) in PROTECTED_REVIEW_STATUSES
    if protected and old_hash != new_hash and not force:
        raise RuntimeError(
            f"Refusing to overwrite reviewed object {path}: "
            f"review_status={existing_fields.get('review_status')}"
        )
    if old_hash == new_hash and merged == existing_fields:
        return "unchanged"
    write_note(path, merged, body, dry_run)
    return "updated"


def atomic_write_json(path: Path, payload: Any, dry_run: bool = False) -> None:
    if dry_run:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    replace_with_retry(temp, path)


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (PermissionError, OSError):
        return True
    return True


@contextmanager
def workflow_lock(lock_path: Path, stale_after_seconds: int = 6 * 60 * 60):
    """Serialize mutating commands; only the owning process may release the lock."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if lock_path.exists():
        age = time.time() - lock_path.stat().st_mtime
        if age > stale_after_seconds:
            try:
                existing = json.loads(lock_path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                existing = {}
            if not _pid_is_alive(int(existing.get("pid", 0) or 0)):
                lock_path.unlink(missing_ok=True)
    owner_token = uuid.uuid4().hex
    try:
        descriptor = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError as exc:
        raise RuntimeError(f"Workflow is already locked: {lock_path}") from exc
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(
                {
                    "pid": os.getpid(),
                    "owner_token": owner_token,
                    "created_at": time.time(),
                },
                handle,
            )
        yield
    finally:
        try:
            current = json.loads(lock_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            current = {}
        if current.get("owner_token") == owner_token:
            lock_path.unlink(missing_ok=True)


def snapshot_files(root: Path, paths: Iterable[Path], snapshot_path: Path) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    for path in sorted(set(paths)):
        resolved = path.resolve()
        try:
            relative = resolved.relative_to(root.resolve()).as_posix()
        except ValueError as exc:
            raise RuntimeError(f"Snapshot path is outside root: {path}") from exc
        rows.append(
            {
                "path": relative,
                "exists": path.exists(),
                "content": path.read_text(encoding="utf-8") if path.exists() else "",
            }
        )
    payload = {"schema": "gigahistoria.file_snapshot", "version": 1, "files": rows}
    atomic_write_json(snapshot_path, payload)
    return payload


def restore_snapshot(root: Path, snapshot_path: Path, dry_run: bool = False) -> int:
    payload = json.loads(snapshot_path.read_text(encoding="utf-8"))
    resolved_root = root.resolve()
    restored = 0
    for row in payload.get("files", []):
        path = (root / str(row["path"])).resolve()
        try:
            path.relative_to(resolved_root)
        except ValueError as exc:
            raise RuntimeError(
                f"Snapshot restore path is outside root: {row['path']}"
            ) from exc
        if dry_run:
            restored += 1
            continue
        if row.get("exists"):
            path.parent.mkdir(parents=True, exist_ok=True)
            temp = path.with_suffix(path.suffix + ".restore.tmp")
            temp.write_text(str(row.get("content", "")), encoding="utf-8")
            replace_with_retry(temp, path)
        else:
            path.unlink(missing_ok=True)
        restored += 1
    return restored


def compact_text(text: str) -> str:
    return re.sub(r"[^\u3400-\u9fff0-9]+", "", text)
