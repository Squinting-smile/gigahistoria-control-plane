"""Bootstrap IngestionBatch and Source notes from the preserved raw corpus."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from local_ids import business_id_for
from settings import CONTENT_VERSION, CONTROL_ROOT, SCHEMA_VERSION, SOURCE_PROFILES, VAULT_ROOT
from vault_io import atomic_write_json, sha256_file, write_note


SOURCE_METADATA: dict[str, dict[str, Any]] = {
    "史记": {"author": "司马迁", "period": "西汉", "genre": "jizhuanti", "responsibility": "zhuan"},
    "汉书": {"author": "班固", "period": "东汉", "genre": "jizhuanti", "responsibility": "zhuan"},
    "史记集解": {"author": "裴骃", "period": "刘宋", "genre": "other", "responsibility": "zhu"},
    "史记索隐": {"author": "司马贞", "period": "唐", "genre": "other", "responsibility": "zhu"},
    "史记正义": {"author": "张守节", "period": "唐", "genre": "other", "responsibility": "shu"},
    "资治通鉴": {"author": "司马光", "period": "北宋", "genre": "biannian", "responsibility": "bian"},
}


def bootstrap_sources(dry_run: bool = False) -> dict[str, Any]:
    raw_root = VAULT_ROOT / "raw"
    raw_files = sorted(raw_root.glob("*.txt"))
    if not raw_files:
        raise RuntimeError("No raw TXT corpus files were found")
    unknown = sorted(path.stem for path in raw_files if path.stem not in SOURCE_PROFILES)
    if unknown:
        raise RuntimeError(f"Raw sources have no configured profile: {unknown}")

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    batch_path = VAULT_ROOT / "00_inbox" / datetime.now().strftime("%Y%m") / "bootstrap_all_sources.md"
    scope = "、".join(path.stem for path in raw_files)
    batch_fields = {
        "type": "ingestion_batch",
        "batch_id": "",
        "batch_name": "原始语料全量初始化",
        "source_scope": scope,
        "status": "pending",
        "imported_at": now,
        "imported_by": "script",
        "tool_version": "gigahistoria-bootstrap/3.1",
        "description": "由 raw 目录自动登记；版本、出版信息待后续书目核验。",
        "schema_version": SCHEMA_VERSION,
        "content_version": CONTENT_VERSION,
        "feishu_record_id": "",
        "last_sync": "",
    }
    batch_fields["batch_id"] = business_id_for(batch_path, batch_fields)
    batch_body = (
        f"# IngestionBatch {batch_fields['batch_name']}\n\n"
        f"## Scope\n{scope}\n\n"
        f"## Description\n{batch_fields['description']}"
    )
    write_note(batch_path, batch_fields, batch_body, dry_run)

    rows = []
    for raw_path in raw_files:
        title = raw_path.stem
        profile = SOURCE_PROFILES[title]
        metadata = SOURCE_METADATA[title]
        source_path = VAULT_ROOT / "01_source" / f"{title}.md"
        fields = {
            "type": "source",
            "source_id": str(profile["subdir"]),
            "title": title,
            "author": metadata["author"],
            "dynasty_or_period": metadata["period"],
            "source_classification": profile["classification"],
            "source_genre": metadata["genre"],
            "sibu_category": "shi",
            "responsibility_type": metadata["responsibility"],
            "edition": "待定",
            "publisher": "待定",
            "publication_year": 0,
            "language": "zh-Hant",
            "license_type": "unknown",
            "access_level": "open",
            "include_in_base": True,
            "chapter_count": 0,
            "batch_id": f"[[{batch_path.stem}]]",
            "bibliographic_note": "试运行登记；底本与出版信息待人工书目核验。",
            "created_at": now,
            "updated_at": now,
            "schema_version": SCHEMA_VERSION,
            "feishu_record_id": "",
            "last_sync": "",
        }
        body = (
            f"# Source {title}\n\n"
            f"## Basic Info\n- Author: {fields['author']}\n"
            f"- Period: {fields['dynasty_or_period']}\n"
            f"- Classification: {fields['source_classification']}\n\n"
            f"## Notes\n{fields['bibliographic_note']}"
        )
        write_note(source_path, fields, body, dry_run)
        rows.append(
            {
                "title": title,
                "source_id": fields["source_id"],
                "raw_path": raw_path.relative_to(VAULT_ROOT).as_posix(),
                "raw_hash": sha256_file(raw_path),
                "source_path": source_path.relative_to(VAULT_ROOT).as_posix(),
            }
        )

    if not dry_run:
        atomic_write_json(
            CONTROL_ROOT / "generation_runs" / "bootstrap" / f"{batch_fields['batch_id']}.json",
            {
                "schema": "gigahistoria.bootstrap_run",
                "schema_version": 1,
                "batch_id": batch_fields["batch_id"],
                "created_at": now,
                "sources": rows,
            },
        )
    return {
        "batch_id": batch_fields["batch_id"],
        "ingestion_batches": 1,
        "sources": len(rows),
        "raw_files": len(raw_files),
    }
