"""Stable local business IDs and migration away from Data Base record IDs."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from settings import CONTROL_ROOT, DATA_TABLES, VAULT_ROOT, source_profile
from vault_io import (
    iter_notes,
    link_target,
    read_note,
    replace_with_retry,
    sha256_text,
    write_note,
)


class LocalIdError(RuntimeError):
    pass


def business_id_for(path: Path, fields: dict[str, Any]) -> str:
    record_type = str(fields.get("type", ""))
    if record_type == "ingestion_batch":
        seed = "|".join(
            (
                str(fields.get("batch_name", "")),
                str(fields.get("source_scope", "")),
                path.stem,
            )
        )
        return f"ib_{sha256_text(seed)[:12]}"
    if record_type == "source":
        title = str(fields.get("title", path.stem))
        return str(source_profile(title)["subdir"])
    if record_type == "source_file":
        source_title = link_target(fields.get("source_id"))
        source_key = str(source_profile(source_title)["subdir"]) if source_title else "src_unknown"
        digest = str(fields.get("file_hash") or sha256_text(str(fields.get("file_path", path))))
        return f"fil_{source_key}_{digest[:10]}"
    if record_type == "entity":
        existing = str(fields.get("entity_id", "")).strip()
        if existing:
            return existing
        seed = "|".join(
            (
                str(fields.get("entity_type", "")),
                str(fields.get("canonical_name", "")),
                path.as_posix(),
            )
        )
        return f"ENT_LOCAL_{sha256_text(seed)[:10].upper()}"
    return path.stem


def migrate_business_ids(
    root: Path = VAULT_ROOT,
    control_root: Path = CONTROL_ROOT,
    clear_remote_state: bool = True,
    dry_run: bool = False,
) -> dict[str, int]:
    counts = {"scanned": 0, "ids_updated": 0, "remote_state_cleared": 0}
    registry: dict[str, dict[str, str]] = {}

    for directory, spec in DATA_TABLES.items():
        type_registry: dict[str, str] = {}
        for path in iter_notes(root / directory):
            fields, body = read_note(path)
            if fields.get("type") != spec.record_type:
                continue
            counts["scanned"] += 1
            local_id = business_id_for(path, fields)
            relative = path.relative_to(root).as_posix()
            previous_path = type_registry.get(local_id)
            if previous_path and previous_path != relative:
                raise LocalIdError(
                    f"Duplicate {spec.id_field} {local_id}: {previous_path}, {relative}"
                )
            type_registry[local_id] = relative

            changed = False
            if fields.get(spec.id_field) != local_id:
                fields[spec.id_field] = local_id
                counts["ids_updated"] += 1
                changed = True
            if clear_remote_state:
                if fields.get("feishu_record_id") or fields.get("last_sync") or fields.get(
                    "sync_content_hash"
                ):
                    counts["remote_state_cleared"] += 1
                    changed = True
                fields["feishu_record_id"] = ""
                fields["last_sync"] = ""
                fields.pop("sync_content_hash", None)
            if changed and not dry_run:
                write_note(path, fields, body)
        registry[spec.record_type] = type_registry

    if not dry_run:
        registry_dir = control_root / "id_registry"
        registry_dir.mkdir(parents=True, exist_ok=True)
        path = registry_dir / "objects.json"
        temp = path.with_suffix(".tmp")
        temp.write_text(
            json.dumps(
                {
                    "schema": "gigahistoria.local_id_registry",
                    "version": 1,
                    "objects": registry,
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        replace_with_retry(temp, path)
        aliases = registry_dir / "aliases.json"
        if not aliases.exists():
            aliases.write_text(
                json.dumps(
                    {
                        "schema": "gigahistoria.local_id_aliases",
                        "version": 1,
                        "aliases": {},
                    },
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
    return counts
