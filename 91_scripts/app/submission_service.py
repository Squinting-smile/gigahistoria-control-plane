"""Secure contributor upload and administrator acceptance workflow."""

from __future__ import annotations

from datetime import datetime
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import uuid
import zipfile
from typing import Any, BinaryIO

from local_ids import business_id_for
from settings import CONTENT_VERSION, CONTROL_ROOT, SCHEMA_VERSION, VAULT_ROOT, source_profile
from vault_io import restore_snapshot, snapshot_files, write_note


UPLOAD_ROOT = VAULT_ROOT / "00_inbox" / "uploads"
MAX_FILE_BYTES = 50 * 1024 * 1024
MAX_EXTRACTED_BYTES = 20 * 1024 * 1024
ALLOWED_EXTENSIONS = {".txt", ".md", ".pdf", ".docx"}
CLASSIFICATIONS = {
    "A_正史", "B_权威注疏考据", "C_通鉴史论", "D_文学演绎",
}


class SubmissionError(RuntimeError):
    pass


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def new_contributor_token() -> str:
    return "gct_" + uuid.uuid4().hex + uuid.uuid4().hex


def _safe_filename(filename: str) -> str:
    name = Path(filename or "").name.strip()
    if not name or name in {".", ".."}:
        raise SubmissionError("文件名无效")
    suffix = Path(name).suffix.lower()
    if suffix not in ALLOWED_EXTENSIONS:
        raise SubmissionError("仅允许 TXT、Markdown、PDF 和 DOCX 文件")
    stem = re.sub(r"[^0-9A-Za-z\u3400-\u9fff._-]+", "_", Path(name).stem).strip("._")
    return f"{stem or 'source'}{suffix}"


def _copy_limited(source: BinaryIO, target: Path) -> tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    target.parent.mkdir(parents=True, exist_ok=False)
    try:
        with target.open("xb") as handle:
            while chunk := source.read(1024 * 1024):
                size += len(chunk)
                if size > MAX_FILE_BYTES:
                    raise SubmissionError("单个文件不能超过 50 MB")
                digest.update(chunk)
                handle.write(chunk)
    except Exception:
        shutil.rmtree(target.parent, ignore_errors=True)
        raise
    if size == 0:
        shutil.rmtree(target.parent, ignore_errors=True)
        raise SubmissionError("不能上传空文件")
    return size, digest.hexdigest()


def _defender_executable() -> Path | None:
    candidates = [Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Windows Defender" / "MpCmdRun.exe"]
    platform = Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "Microsoft" / "Windows Defender" / "Platform"
    if platform.exists():
        candidates.extend(
            path / "MpCmdRun.exe" for path in sorted(platform.iterdir(), reverse=True) if path.is_dir()
        )
    return next((path for path in candidates if path.is_file()), None)


def scan_file(path: Path) -> dict[str, Any]:
    executable = _defender_executable()
    if not executable:
        return {"status": "unavailable", "engine": "windows_defender"}
    try:
        state = subprocess.run(
            [
                "powershell", "-NoProfile", "-Command",
                "$s=Get-MpComputerStatus; if($s.AntivirusEnabled){'enabled'}else{'disabled'}",
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if state.returncode == 0 and state.stdout.strip() == "disabled":
            return {
                "status": "unavailable",
                "engine": "windows_defender",
                "reason": "product_disabled",
            }
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass
    try:
        result = subprocess.run(
            [str(executable), "-Scan", "-ScanType", "3", "-File", str(path), "-DisableRemediation"],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {"status": "failed", "engine": "windows_defender", "reason": "timeout"}
    return {
        "status": "passed" if result.returncode == 0 else "failed",
        "engine": "windows_defender",
        "exit_code": result.returncode,
    }


def _extract_text(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix in {".txt", ".md"}:
        raw = path.read_bytes()
        if b"\x00" in raw:
            raise SubmissionError("文本文件包含二进制空字节")
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise SubmissionError("文本文件必须使用 UTF-8 编码") from exc
    elif suffix == ".pdf":
        try:
            from pypdf import PdfReader
        except ImportError as exc:
            raise SubmissionError("PDF 解析组件尚未安装") from exc
        reader = PdfReader(path)
        if len(reader.pages) > 2000:
            raise SubmissionError("PDF 页数超过 2000 页限制")
        text = "\n".join(page.extract_text() or "" for page in reader.pages)
    else:
        with zipfile.ZipFile(path) as archive:
            names = set(archive.namelist())
            if "[Content_Types].xml" not in names or "word/document.xml" not in names:
                raise SubmissionError("文件不是有效的 DOCX 文档")
            expanded = sum(item.file_size for item in archive.infolist())
            if expanded > 100 * 1024 * 1024:
                raise SubmissionError("DOCX 解压后内容过大")
        try:
            from docx import Document
        except ImportError as exc:
            raise SubmissionError("DOCX 解析组件尚未安装") from exc
        document = Document(path)
        text = "\n".join(paragraph.text for paragraph in document.paragraphs)

    text = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if len(text.encode("utf-8")) > MAX_EXTRACTED_BYTES:
        raise SubmissionError("提取后的文本超过 20 MB")
    if len(re.sub(r"\s+", "", text)) < 20:
        raise SubmissionError("未提取到足够的正文；扫描 PDF 需先完成 OCR")
    return text


def validate_metadata(metadata: dict[str, Any]) -> dict[str, Any]:
    title = str(metadata.get("title", "")).strip()
    if not title or len(title) > 120 or any(char in title for char in '<>:"/\\|?*'):
        raise SubmissionError("书名为空、过长或包含路径字符")
    classification = str(metadata.get("source_classification", "D_文学演绎"))
    if classification not in CLASSIFICATIONS:
        raise SubmissionError("史料分类不在允许范围内")
    if not bool(metadata.get("copyright_confirmed")):
        raise SubmissionError("上传者必须确认有权提交该材料")
    return {
        "title": title,
        "author": str(metadata.get("author", "待定")).strip()[:120] or "待定",
        "dynasty_or_period": str(metadata.get("dynasty_or_period", "待定")).strip()[:80] or "待定",
        "edition": str(metadata.get("edition", "待定")).strip()[:200] or "待定",
        "chapter_scope": str(metadata.get("chapter_scope", "全书")).strip()[:200] or "全书",
        "source_note": str(metadata.get("source_note", "")).strip()[:2000],
        "source_classification": classification,
        "license_type": str(metadata.get("license_type", "unknown")).strip()[:60] or "unknown",
        "copyright_confirmed": True,
    }


def create_submission(store, contributor: dict[str, Any], filename: str, media_type: str, stream: BinaryIO, metadata: dict[str, Any]) -> dict[str, Any]:
    clean_metadata = validate_metadata(metadata)
    submission_id = "SUB_" + uuid.uuid4().hex[:20].upper()
    safe_name = _safe_filename(filename)
    path = UPLOAD_ROOT / submission_id / safe_name
    size, digest = _copy_limited(stream, path)
    duplicate = store.duplicate_submission(digest)
    if duplicate:
        shutil.rmtree(path.parent, ignore_errors=True)
        raise SubmissionError(f"文件内容已提交：{duplicate['submission_id']}")
    defender = scan_file(path)
    try:
        text = _extract_text(path)
        extraction = {
            "status": "passed",
            "characters": len(text),
            "contains_latin": bool(re.search(r"[A-Za-z]", text)),
            "text_hash": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        }
    except SubmissionError as exc:
        text = ""
        extraction = {"status": "failed", "reason": str(exc)}
    checks = {
        "defender": defender,
        "extraction": extraction,
        "safe_to_accept": defender["status"] == "passed" and extraction["status"] == "passed",
        "acceptance_allowed": defender["status"] in {"passed", "unavailable"} and extraction["status"] == "passed",
    }
    row = store.create_submission(
        {
            "submission_id": submission_id,
            "contributor_id": contributor["contributor_id"],
            "original_name": filename,
            "stored_path": path.relative_to(VAULT_ROOT).as_posix(),
            "file_hash": digest,
            "file_size": size,
            "media_type": media_type or "application/octet-stream",
            "metadata": clean_metadata,
            "checks": checks,
            "status": "pending_acceptance" if checks["acceptance_allowed"] else "machine_check_failed",
            "submitted_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
    )
    return row


def acceptance_preview(store, submission_id: str) -> dict[str, Any]:
    row = store.get_submission(submission_id)
    if not row:
        raise SubmissionError("提交记录不存在")
    if row["status"] != "pending_acceptance":
        raise SubmissionError(f"当前状态不能接收：{row['status']}")
    if not row["checks"].get("acceptance_allowed", row["checks"].get("safe_to_accept")):
        raise SubmissionError("机器检查尚未通过")
    upload_path = VAULT_ROOT / row["stored_path"]
    if not upload_path.is_file():
        raise SubmissionError("隔离区原始文件不存在")
    if hashlib.sha256(upload_path.read_bytes()).hexdigest() != row["file_hash"]:
        raise SubmissionError("隔离区原始文件哈希已变化")
    title = row["metadata"]["title"]
    paths = {
        "raw": f"raw/{title}.txt",
        "source": f"01_source/{title}.md",
        "ingestion_batch": f"00_inbox/{datetime.now():%Y%m}/submission_{submission_id}.md",
    }
    conflicts = [relative for relative in paths.values() if (VAULT_ROOT / relative).exists()]
    return {
        "submission_id": submission_id,
        "title": title,
        "file_hash": row["file_hash"],
        "characters": row["checks"]["extraction"]["characters"],
        "paths": paths,
        "conflicts": conflicts,
        "can_execute": not conflicts,
        "changed": 3,
    }


def accept_submission(store, submission_id: str, reviewer: str, decision_note: str) -> dict[str, Any]:
    preview = acceptance_preview(store, submission_id)
    if not preview["can_execute"]:
        raise SubmissionError(f"目标路径已存在：{preview['conflicts']}")
    row = store.get_submission(submission_id)
    assert row is not None
    metadata = row["metadata"]
    upload_path = VAULT_ROOT / row["stored_path"]
    text = _extract_text(upload_path)
    paths = {key: VAULT_ROOT / value for key, value in preview["paths"].items()}
    transaction_id = "INGEST_" + uuid.uuid4().hex[:20].upper()
    snapshot_path = CONTROL_ROOT / "transactions" / f"{transaction_id}.json"
    snapshot_files(VAULT_ROOT, paths.values(), snapshot_path)
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        raw_path = paths["raw"]
        raw_path.parent.mkdir(parents=True, exist_ok=True)
        temp = raw_path.with_suffix(".txt.tmp")
        temp.write_text(text + "\n", encoding="utf-8")
        temp.replace(raw_path)

        batch_fields = {
            "type": "ingestion_batch", "batch_id": "", "batch_name": f"远程提交：{metadata['title']}",
            "source_scope": metadata["chapter_scope"], "status": "pending", "imported_at": now,
            "imported_by": [row["contributor_id"], reviewer], "tool_version": "gigahistoria-submission/1.0",
            "description": decision_note or metadata["source_note"] or "远程贡献者提交，管理员已接收。",
            "schema_version": SCHEMA_VERSION, "content_version": CONTENT_VERSION,
            "feishu_record_id": "", "last_sync": "",
        }
        batch_fields["batch_id"] = business_id_for(paths["ingestion_batch"], batch_fields)
        write_note(
            paths["ingestion_batch"], batch_fields,
            f"# IngestionBatch {batch_fields['batch_name']}\n\n## Scope\n{batch_fields['source_scope']}\n\n## Description\n{batch_fields['description']}",
        )

        profile = source_profile(metadata["title"])
        source_fields = {
            "type": "source", "source_id": profile["subdir"], "title": metadata["title"],
            "author": metadata["author"], "source_classification": metadata["source_classification"],
            "source_genre": "other", "sibu_category": "shi", "responsibility_type": "zhuan",
            "dynasty_or_period": metadata["dynasty_or_period"], "edition": metadata["edition"],
            "publisher": "待定", "publication_year": 0, "language": "zh-Hant",
            "access_level": "open", "license_type": metadata["license_type"], "include_in_base": True,
            "bibliographic_note": metadata["source_note"] or "远程提交，书目信息待复核。",
            "chapter_count": 0, "batch_id": f"[[{paths['ingestion_batch'].stem}]]",
            "created_at": now, "updated_at": now, "schema_version": SCHEMA_VERSION,
            "feishu_record_id": "", "last_sync": "",
        }
        write_note(
            paths["source"], source_fields,
            f"# Source {metadata['title']}\n\n## Basic Info\n- Author: {metadata['author']}\n- Period: {metadata['dynasty_or_period']}\n- Classification: {metadata['source_classification']}\n\n## Notes\n{source_fields['bibliographic_note']}",
        )
    except Exception:
        restore_snapshot(VAULT_ROOT, snapshot_path)
        raise
    store.update_submission(submission_id, "accepted", reviewer, decision_note, preview["paths"])
    return {"submission_id": submission_id, "status": "accepted", "paths": preview["paths"], "transaction_id": transaction_id}


def reject_submission(store, submission_id: str, reviewer: str, decision_note: str) -> dict[str, Any]:
    row = store.get_submission(submission_id)
    if not row or row["status"] not in {"pending_acceptance", "machine_check_failed"}:
        raise SubmissionError("当前提交不能驳回")
    return store.update_submission(submission_id, "rejected", reviewer, decision_note) or {}


def withdraw_submission(store, submission_id: str, contributor_id: str) -> dict[str, Any]:
    row = store.get_submission(submission_id)
    if not row or row["contributor_id"] != contributor_id:
        raise SubmissionError("提交记录不存在")
    if row["status"] not in {"pending_acceptance", "machine_check_failed"}:
        raise SubmissionError("当前提交不能撤回")
    return store.update_submission(submission_id, "withdrawn") or {}
