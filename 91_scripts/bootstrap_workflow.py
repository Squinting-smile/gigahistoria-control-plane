"""Bootstrap IngestionBatch and Source notes from the preserved raw corpus."""

from __future__ import annotations

import json
import shutil
import sqlite3
from datetime import datetime
from typing import Any

from local_ids import business_id_for
from settings import (
    CONTENT_VERSION,
    CONTROL_ROOT,
    SCHEMA_VERSION,
    VAULT_ROOT,
)
from source_catalog import (
    get_source_entry,
    missing_fields,
    save_source_entry,
    source_profile_for,
)
from vault_io import (
    atomic_write_json,
    iter_notes,
    link_target,
    read_note,
    sha256_file,
    sha256_text,
    write_note,
)


def _bootstrap_runs() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    root = CONTROL_ROOT / "generation_runs" / "bootstrap"
    for path in sorted(root.glob("*.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(payload, dict) and isinstance(payload.get("sources"), list):
            rows.append(payload)
    return rows


def list_import_candidates() -> list[dict[str, Any]]:
    imported_hashes: dict[str, str] = {}
    imported_versions: dict[str, str] = {}
    imported_candidates: dict[str, str] = {}
    imported_titles: set[str] = set()
    for run in _bootstrap_runs():
        for row in run.get("sources", []):
            if not isinstance(row, dict):
                continue
            raw_hash = str(row.get("raw_hash", ""))
            title = str(row.get("title", ""))
            if raw_hash:
                imported_hashes[raw_hash] = str(run.get("batch_id", ""))
            version_id = str(row.get("source_version_id", ""))
            candidate_id = str(row.get("candidate_id", ""))
            if version_id:
                imported_versions[version_id] = str(run.get("batch_id", ""))
            if candidate_id:
                imported_candidates[candidate_id] = str(run.get("batch_id", ""))
            if title:
                imported_titles.add(title)
    registrations: list[dict[str, Any]] = []
    for registration_path in sorted((CONTROL_ROOT / "source_uploads").glob("*.json")):
        try:
            registration = json.loads(registration_path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(registration, dict):
            registrations.append(registration)
    candidates = []
    for registration in registrations:
        title = str(registration.get("title", "")).strip()
        candidate_id = str(
            registration.get("submission_id") or registration.get("candidate_id") or ""
        )
        raw_relative = str(
            registration.get("candidate_path") or registration.get("raw_path") or ""
        ).strip()
        path = VAULT_ROOT / raw_relative
        allowed_root = (
            CONTROL_ROOT / "candidates"
            if registration.get("candidate_path")
            else VAULT_ROOT / "raw"
        )
        try:
            path.resolve().relative_to(allowed_root.resolve())
        except ValueError:
            continue
        if not title or not path.is_file() or path.suffix.lower() != ".txt":
            continue
        raw_hash = sha256_file(path)
        source_version_id = str(registration.get("source_version_id", ""))
        profile = get_source_entry(title)
        missing = missing_fields(title)
        profile_known = profile is not None and not missing
        source_path = VAULT_ROOT / "01_source" / f"{title}.md"
        source_exists = source_path.exists()
        current_include_in_base = False
        if source_exists:
            source_fields, _ = read_note(source_path)
            current_include_in_base = bool(source_fields.get("include_in_base", False))
        registry_status = str(registration.get("status", "accepted"))
        if registry_status == "superseded":
            status = "superseded"
        elif source_version_id and candidate_id in imported_candidates:
            status = "imported"
        elif source_version_id and source_version_id in imported_versions:
            status = "imported"
        elif raw_hash in imported_hashes:
            status = "imported"
        elif title in imported_titles:
            status = "changed"
        elif not profile_known:
            status = "profile_missing"
        else:
            status = "new"
        candidates.append(
            {
                "candidate_id": candidate_id or f"raw_{raw_hash[:12]}",
                "title": title,
                "raw_path": path.relative_to(VAULT_ROOT).as_posix(),
                "raw_hash": raw_hash,
                "text_hash": str(registration.get("text_hash", raw_hash)),
                "file_hash": str(registration.get("file_hash", "")),
                "original_path": str(registration.get("original_path", "")),
                "original_name": str(registration.get("original_name", "")),
                "asset_id": str(registration.get("asset_id", "")),
                "source_work_id": str(registration.get("source_work_id", "")),
                "source_version_id": source_version_id,
                "metadata": registration.get("metadata", {}),
                "parser": registration.get("parser", {}),
                "quality": registration.get("quality", {}),
                "size_bytes": path.stat().st_size,
                "modified_at": datetime.fromtimestamp(path.stat().st_mtime).isoformat(timespec="seconds"),
                "status": status,
                "eligible": status in {"new", "changed"} and profile_known,
                "profile_known": profile_known,
                "profile": profile or {},
                "missing_profile_fields": missing,
                "imported_batch_id": (
                    (imported_candidates.get(candidate_id) if source_version_id else "")
                    or imported_versions.get(source_version_id)
                    or imported_hashes.get(raw_hash, "")
                ),
                "source_exists": source_exists,
                "include_in_base": current_include_in_base,
            }
        )
    return candidates


def list_ingestion_batches() -> list[dict[str, Any]]:
    note_fields: dict[str, dict[str, Any]] = {}
    for path in iter_notes(VAULT_ROOT / "00_inbox"):
        fields, _ = read_note(path)
        batch_id = str(fields.get("batch_id", ""))
        if fields.get("type") == "ingestion_batch" and batch_id:
            note_fields[batch_id] = fields
    batches = []
    for run in _bootstrap_runs():
        batch_id = str(run.get("batch_id", ""))
        fields = note_fields.get(batch_id, {})
        sources = []
        for row in run.get("sources", []):
            if not isinstance(row, dict):
                continue
            title = str(row.get("title", ""))
            include_in_base = row.get("include_in_base")
            if include_in_base is None:
                source_path = VAULT_ROOT / str(row.get("source_path", ""))
                if source_path.exists():
                    include_in_base = bool(read_note(source_path)[0].get("include_in_base", False))
            sources.append(
                {
                    "candidate_id": str(row.get("candidate_id", "")),
                    "title": title,
                    "source_id": str(row.get("source_id", "")),
                    "asset_id": str(row.get("asset_id", "")),
                    "source_work_id": str(row.get("source_work_id", "")),
                    "source_version_id": str(row.get("source_version_id", "")),
                    "raw_path": str(row.get("raw_path", "")),
                    "raw_hash": str(row.get("raw_hash", "")),
                    "snapshot_path": str(row.get("snapshot_path", row.get("raw_path", ""))),
                    "original_asset_path": str(row.get("original_asset_path", "")),
                    "asset_manifest_path": str(row.get("asset_manifest_path", "")),
                    "include_in_base": bool(include_in_base),
                }
            )
        batches.append(
            {
                "batch_id": batch_id,
                "batch_name": str(fields.get("batch_name") or run.get("batch_name") or batch_id),
                "source_scope": str(fields.get("source_scope") or run.get("source_scope") or "、".join(row["title"] for row in sources)),
                "description": str(fields.get("description") or run.get("description") or ""),
                "status": str(fields.get("status") or run.get("status") or "completed"),
                "imported_at": str(fields.get("imported_at") or run.get("created_at") or ""),
                "sources": sources,
                "source_count": len(sources),
            }
        )
    return sorted(batches, key=lambda row: row["imported_at"], reverse=True)


def get_ingestion_batch(batch_id: str) -> dict[str, Any]:
    batch = next((row for row in list_ingestion_batches() if row["batch_id"] == batch_id), None)
    if not batch:
        raise RuntimeError(f"导入批次不存在: {batch_id}")
    if batch["status"] != "completed":
        raise RuntimeError(f"导入批次尚未完成: {batch_id}")
    return batch


def cancel_ingestion_batch(batch_id: str, dry_run: bool = True) -> dict[str, Any]:
    batch = next(
        (row for row in list_ingestion_batches() if row["batch_id"] == batch_id),
        None,
    )
    if not batch:
        raise RuntimeError(f"导入批次不存在: {batch_id}")
    if batch["status"] == "cancelled":
        raise RuntimeError("该导入批次已经作废")
    source_ids = {row["source_id"] for row in batch["sources"] if row["source_id"]}
    downstream: list[str] = []
    for directory in (
        "02_source_file", "03_chapter", "04_segment", "05_corpus_segment",
        "06_element", "07_entity", "08_relation", "09_evidence",
        "10_confidence_assessment", "11_term",
    ):
        for path in iter_notes(VAULT_ROOT / directory):
            fields, _ = read_note(path)
            linked = link_target(fields.get("source_id"))
            if linked in source_ids:
                downstream.append(path.relative_to(VAULT_ROOT).as_posix())
                if len(downstream) >= 20:
                    break
        if len(downstream) >= 20:
            break
    result = {
        "batch_id": batch_id,
        "status": batch["status"],
        "downstream_objects": len(downstream),
        "blocking_examples": downstream[:5],
        "can_execute": not downstream,
        "changed": 2,
    }
    if dry_run or downstream:
        return result
    batch_note = next(
        (
            path
            for path in iter_notes(VAULT_ROOT / "00_inbox")
            if str(read_note(path)[0].get("batch_id", "")) == batch_id
        ),
        None,
    )
    run_path = CONTROL_ROOT / "generation_runs" / "bootstrap" / f"{batch_id}.json"
    if not batch_note or not run_path.is_file():
        raise RuntimeError("导入批次清单不完整，已停止作废")
    fields, body = read_note(batch_note)
    fields["status"] = "cancelled"
    fields["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    write_note(batch_note, fields, body, False)
    run = json.loads(run_path.read_text(encoding="utf-8-sig"))
    run["status"] = "cancelled"
    run["cancelled_at"] = fields["updated_at"]
    atomic_write_json(run_path, run)
    return {**result, "status": "cancelled"}


def bootstrap_sources(
    dry_run: bool = False,
    batch_name: str | None = None,
    source_scope: str | None = None,
    description: str | None = None,
    include_in_base_sources: list[str] | None = None,
    selected_sources: list[str] | None = None,
    selected_candidate_ids: list[str] | None = None,
) -> dict[str, Any]:
    candidates = list_import_candidates()
    candidate_by_id = {row["candidate_id"]: row for row in candidates}
    if selected_candidate_ids is not None:
        unknown_ids = sorted(set(selected_candidate_ids) - set(candidate_by_id))
        if unknown_ids:
            raise RuntimeError(f"导入范围包含未知候选: {unknown_ids}")
        selected_candidates = [candidate_by_id[item] for item in selected_candidate_ids]
    else:
        selected_titles = set(
            (row["title"] for row in candidates if row["eligible"])
            if selected_sources is None
            else selected_sources
        )
        selected_candidates = [
            row for row in candidates if row["title"] in selected_titles
        ]
        duplicate_titles = sorted(
            title
            for title in selected_titles
            if sum(1 for row in selected_candidates if row["title"] == title) > 1
        )
        if duplicate_titles:
            raise RuntimeError(
                f"同名史籍存在多个版本，必须按候选 ID 选择: {duplicate_titles}"
            )
        unknown_titles = sorted(
            selected_titles - {row["title"] for row in selected_candidates}
        )
        if unknown_titles:
            raise RuntimeError(f"导入范围包含未知史料: {unknown_titles}")
    if not selected_candidates:
        raise RuntimeError("导入范围必须至少选择一部史料")
    unavailable = [row for row in selected_candidates if not row["eligible"]]
    if unavailable:
        details = "、".join(
            f"{row['title']}({row['status']})" for row in unavailable
        )
        raise RuntimeError(f"导入范围包含不可导入材料: {details}")
    work_versions: dict[str, list[dict[str, Any]]] = {}
    for row in selected_candidates:
        work_key = str(row.get("source_work_id") or row["title"])
        work_versions.setdefault(work_key, []).append(row)
    repeated_works = [rows for rows in work_versions.values() if len(rows) > 1]
    if repeated_works:
        details = "；".join(
            f"{rows[0]['title']}: {', '.join(row['candidate_id'] for row in rows)}"
            for rows in repeated_works
        )
        raise RuntimeError(f"同一作品一个批次只能导入一个版本: {details}")
    selected_candidates.sort(key=lambda row: (row["title"], row["candidate_id"]))
    titles = [row["title"] for row in selected_candidates]
    batch_name = (batch_name or "").strip()
    derived_scope = "、".join(titles)
    source_scope = derived_scope
    description = (
        description or "由 raw 目录登记；版本、出版信息待后续书目核验。"
    ).strip()
    if not batch_name or not source_scope or not description:
        raise RuntimeError("批次名称、导入范围和批次说明均不能为空")
    requested_included = set(include_in_base_sources or [])
    unknown_included = sorted(requested_included - set(titles))
    if unknown_included:
        raise RuntimeError(f"标记为核心基础史籍的材料不在本次导入范围内: {unknown_included}")
    included: set[str] = set()
    for title in titles:
        source_path = VAULT_ROOT / "01_source" / f"{title}.md"
        if source_path.exists():
            existing_fields, _ = read_note(source_path)
            if existing_fields.get("type") != "source":
                raise RuntimeError(f"现有文件不是 Source 记录: {source_path}")
            if bool(existing_fields.get("include_in_base", False)):
                included.add(title)
        elif title in requested_included:
            included.add(title)

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    manifest_material = {
        "batch_name": batch_name,
        "source_scope": source_scope,
        "description": description,
        "sources": [
            {
                "candidate_id": row["candidate_id"],
                "title": row["title"],
                "source_version_id": row.get("source_version_id", ""),
                "raw_hash": row["raw_hash"],
                "include_in_base": row["title"] in included,
            }
            for row in selected_candidates
        ],
    }
    manifest_digest = sha256_text(json.dumps(manifest_material, ensure_ascii=False, sort_keys=True))
    batch_path = (
        VAULT_ROOT
        / "00_inbox"
        / datetime.now().strftime("%Y%m")
        / f"ingest_{manifest_digest[:16]}.md"
    )
    batch_fields = {
        "type": "ingestion_batch",
        "batch_id": "",
        "batch_name": batch_name,
        "source_scope": source_scope,
        "status": "completed",
        "imported_at": now,
        "imported_by": "script",
        "tool_version": "gigahistoria-bootstrap/3.1",
        "description": description,
        "schema_version": SCHEMA_VERSION,
        "content_version": CONTENT_VERSION,
        "feishu_record_id": "",
        "last_sync": "",
    }
    batch_fields["batch_id"] = business_id_for(batch_path, batch_fields)
    if batch_path.exists():
        raise RuntimeError(f"相同批次清单已经存在: {batch_fields['batch_id']}")
    batch_body = (
        f"# IngestionBatch {batch_fields['batch_name']}\n\n"
        f"## Scope\n{source_scope}\n\n"
        f"## Description\n{batch_fields['description']}"
    )
    write_note(batch_path, batch_fields, batch_body, dry_run)

    rows = []
    imported_submission_ids: list[str] = []
    sources_created = 0
    sources_reused = 0
    for candidate in selected_candidates:
        raw_path = VAULT_ROOT / candidate["raw_path"]
        title = candidate["title"]
        profile = source_profile_for(title)
        catalog_metadata = get_source_entry(title)
        if not catalog_metadata:
            raise RuntimeError(f"史籍缺少书目配置: {title}")
        reviewed_metadata = candidate.get("metadata") or {}
        metadata = {
            **catalog_metadata,
            "author": reviewed_metadata.get("author") or catalog_metadata["author"],
            "period": reviewed_metadata.get("dynasty_or_period") or catalog_metadata["period"],
            "classification": reviewed_metadata.get("source_classification") or catalog_metadata["classification"],
            "edition": reviewed_metadata.get("edition") or catalog_metadata.get("edition", "待定"),
            "license_type": reviewed_metadata.get("license_type") or catalog_metadata.get("license_type", "unknown"),
            "bibliographic_note": reviewed_metadata.get("source_note") or catalog_metadata.get("bibliographic_note", ""),
        }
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
            "edition": metadata.get("edition", "待定"),
            "publisher": metadata.get("publisher", "待定"),
            "publication_year": metadata.get("publication_year", 0),
            "language": metadata.get("language", "zh-Hant"),
            "license_type": metadata.get("license_type", "unknown"),
            "access_level": metadata.get("access_level", "open"),
            "include_in_base": title in included,
            "chapter_count": 0,
            "batch_id": f"[[{batch_path.stem}]]",
            "bibliographic_note": metadata.get("bibliographic_note", "原始语料登记；底本与出版信息待人工书目核验。"),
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
        source_created = not source_path.exists()
        if source_created:
            write_note(source_path, fields, body, dry_run)
            sources_created += 1
        else:
            sources_reused += 1
        version_key = candidate.get("source_version_id") or sha256_file(raw_path)
        asset_root = CONTROL_ROOT / "import_assets" / version_key
        snapshot_path = asset_root / "normalized.txt"
        original_source = VAULT_ROOT / str(candidate.get("original_path", ""))
        original_suffix = original_source.suffix.lower() if original_source.is_file() else ""
        original_asset = asset_root / f"original{original_suffix}" if original_suffix else None
        if not dry_run:
            asset_root.mkdir(parents=True, exist_ok=True)
            if not snapshot_path.exists():
                shutil.copyfile(raw_path, snapshot_path)
            if original_asset and not original_asset.exists():
                shutil.copyfile(original_source, original_asset)
            formal_raw = VAULT_ROOT / "raw" / f"{title}.txt"
            formal_raw.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(snapshot_path, formal_raw)
            save_source_entry(
                title,
                {
                    **metadata,
                    "dynasty": catalog_metadata.get("dynasty", "UNK"),
                    "independence_group": catalog_metadata.get("independence_group", title),
                    "responsibility": catalog_metadata.get("responsibility", "zhuan"),
                    "genre": catalog_metadata.get("genre", "other"),
                },
            )
            atomic_write_json(
                asset_root / "manifest.json",
                {
                    "schema": "gigahistoria.source_asset",
                    "schema_version": 1,
                    "candidate_id": candidate["candidate_id"],
                    "asset_id": candidate.get("asset_id", ""),
                    "source_work_id": candidate.get("source_work_id", ""),
                    "source_version_id": candidate.get("source_version_id", ""),
                    "title": title,
                    "original_name": candidate.get("original_name", ""),
                    "original_file_hash": candidate.get("file_hash", ""),
                    "normalized_file_hash": sha256_file(snapshot_path),
                    "parser": candidate.get("parser", {}),
                    "quality": candidate.get("quality", {}),
                    "confirmed_metadata": reviewed_metadata,
                    "imported_at": now,
                },
            )
            registry_path = CONTROL_ROOT / "source_uploads" / f"{candidate['candidate_id']}.json"
            if registry_path.is_file():
                registry = json.loads(registry_path.read_text(encoding="utf-8-sig"))
                registry["status"] = "imported"
                registry["imported_batch_id"] = batch_fields["batch_id"]
                atomic_write_json(registry_path, registry)
            imported_submission_ids.append(candidate["candidate_id"])
        rows.append(
            {
                "candidate_id": candidate["candidate_id"],
                "title": title,
                "source_id": fields["source_id"],
                "asset_id": candidate.get("asset_id", ""),
                "source_work_id": candidate.get("source_work_id", ""),
                "source_version_id": candidate.get("source_version_id", ""),
                "submission_id": candidate["candidate_id"],
                "raw_path": f"raw/{title}.txt",
                "raw_hash": sha256_file(raw_path),
                "snapshot_path": snapshot_path.relative_to(VAULT_ROOT).as_posix(),
                "original_asset_path": (
                    original_asset.relative_to(VAULT_ROOT).as_posix()
                    if original_asset else ""
                ),
                "asset_manifest_path": (asset_root / "manifest.json").relative_to(VAULT_ROOT).as_posix(),
                "source_path": source_path.relative_to(VAULT_ROOT).as_posix(),
                "include_in_base": title in included,
                "source_created": source_created,
            }
        )

    if not dry_run:
        atomic_write_json(
            CONTROL_ROOT / "generation_runs" / "bootstrap" / f"{batch_fields['batch_id']}.json",
            {
                "schema": "gigahistoria.bootstrap_run",
                "schema_version": 1,
                "batch_id": batch_fields["batch_id"],
                "batch_name": batch_name,
                "source_scope": source_scope,
                "description": description,
                "status": "completed",
                "created_at": now,
                "sources": rows,
            },
        )
        control_db = CONTROL_ROOT / "control.db"
        if control_db.is_file() and imported_submission_ids:
            connection = sqlite3.connect(control_db)
            try:
                imported_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                tables = {
                    row[0]
                    for row in connection.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table'"
                    ).fetchall()
                }
                if "submissions" in tables:
                    connection.executemany(
                        """UPDATE submissions SET status = 'imported'
                        WHERE submission_id = ? AND status = 'accepted'""",
                        [(submission_id,) for submission_id in imported_submission_ids],
                    )
                if "submission_events" in tables:
                    connection.executemany(
                        """INSERT INTO submission_events
                        (submission_id, event_type, from_status, to_status, actor, note, created_at)
                        VALUES (?, 'status_changed', 'accepted', 'imported', 'script',
                        '正式导入批次', ?)""",
                        [
                            (submission_id, imported_at)
                            for submission_id in imported_submission_ids
                        ],
                    )
                connection.commit()
            finally:
                connection.close()
    return {
        "batch_id": batch_fields["batch_id"],
        "ingestion_batches": 1,
        "sources": len(rows),
        "sources_created": sources_created,
        "sources_reused": sources_reused,
        "raw_files": len(selected_candidates),
        "available_raw_files": len(candidates),
        "included_in_base": len(included),
        "original_assets": sum(
            1 for row in selected_candidates if row.get("original_path")
        ),
        "quality_warnings": sum(
            len(row.get("quality", {}).get("warnings", []))
            for row in selected_candidates
        ),
        "candidate_ids": [row["candidate_id"] for row in selected_candidates],
        "source_version_ids": [
            row.get("source_version_id", "") for row in selected_candidates
        ],
    }
