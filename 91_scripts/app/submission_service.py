"""Secure contributor upload and administrator acceptance workflow."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import unicodedata
import uuid
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any, BinaryIO

from settings import CONTROL_ROOT, VAULT_ROOT
from bootstrap_workflow import list_import_candidates, list_ingestion_batches
from source_catalog import delete_user_source_entry, get_source_entry, save_source_entry
from vault_io import (
    atomic_write_json,
    restore_snapshot,
    sha256_file,
    snapshot_files,
    workflow_lock,
)

UPLOAD_ROOT = VAULT_ROOT / "00_inbox" / "uploads"
MAX_FILE_BYTES = 50 * 1024 * 1024
MAX_EXTRACTED_BYTES = 20 * 1024 * 1024
MAX_DAILY_SUBMISSIONS = int(os.environ.get("GIGAHISTORIA_DAILY_UPLOAD_COUNT", "20"))
MAX_DAILY_UPLOAD_BYTES = int(
    os.environ.get("GIGAHISTORIA_DAILY_UPLOAD_BYTES", str(200 * 1024 * 1024))
)
MAX_TOTAL_UPLOAD_BYTES = int(
    os.environ.get("GIGAHISTORIA_TOTAL_UPLOAD_BYTES", str(2 * 1024 * 1024 * 1024))
)
ALLOWED_EXTENSIONS = {".txt", ".md", ".pdf", ".docx"}
CLASSIFICATIONS = {
    "A_正史", "B_权威注疏考据", "C_通鉴史论", "D_文学演绎", "U_待分类",
}


def _stable_id(prefix: str, material: str, length: int = 20) -> str:
    return f"{prefix}_{hashlib.sha256(material.encode('utf-8')).hexdigest()[:length].upper()}"


def normalized_work_title(title: str) -> str:
    normalized = unicodedata.normalize("NFKC", title)
    normalized = re.sub(r"[\s《》〈〉·・._-]+", "", normalized)
    return normalized.translate(str.maketrans({"記": "记", "隱": "隐", "義": "义", "鑑": "鉴", "資": "资"}))


def source_identity(title: str, edition: str, text_hash: str, file_hash: str) -> dict[str, str]:
    work_id = _stable_id("SW", normalized_work_title(title), 16)
    return {
        "asset_id": _stable_id("SA", file_hash, 20),
        "source_work_id": work_id,
        "source_version_id": _stable_id(
            "SV", f"{work_id}\n{edition.strip()}\n{text_hash}", 20
        ),
    }


def _parser_identity(path: Path) -> tuple[str, str]:
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        try:
            import pypdf

            return "pypdf", str(getattr(pypdf, "__version__", "unknown"))
        except ImportError:
            return "pypdf", "missing"
    if suffix == ".docx":
        try:
            import docx

            return "python-docx", str(getattr(docx, "__version__", "unknown"))
        except ImportError:
            return "python-docx", "missing"
    return "builtin-text", "1"


def _content_quality(text: str) -> dict[str, Any]:
    compact = re.sub(r"\s+", "", text)
    cjk = len(re.findall(r"[\u3400-\u9fff]", compact))
    latin = len(re.findall(r"[A-Za-z]", compact))
    replacement = compact.count("\ufffd")
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    duplicate_lines = len(lines) - len(set(lines))
    cjk_ratio = cjk / max(len(compact), 1)
    duplicate_ratio = duplicate_lines / max(len(lines), 1)
    warnings: list[str] = []
    if cjk_ratio < 0.2:
        warnings.append("中文字符比例较低，请确认是否属于本项目史料")
    if replacement:
        warnings.append("正文包含乱码替换字符")
    if duplicate_ratio > 0.35 and len(lines) >= 10:
        warnings.append("重复行比例较高，可能存在页眉页脚或解析重复")
    modern_document_signals = sum(
        1
        for marker in (
            "个人简历", "求职意向", "教育经历", "联系电话", "电子邮箱", "工作经历",
        )
        if marker in text[:12000]
    )
    if modern_document_signals >= 2:
        warnings.append("内容疑似现代履历或事务文档，请确认不是误上传")
    return {
        "characters": len(text),
        "nonspace_characters": len(compact),
        "cjk_characters": cjk,
        "latin_characters": latin,
        "cjk_ratio": round(cjk_ratio, 4),
        "replacement_characters": replacement,
        "duplicate_line_ratio": round(duplicate_ratio, 4),
        "modern_document_signals": modern_document_signals,
        "warnings": warnings,
        "content_review_required": bool(warnings),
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


def _validate_file_signature(path: Path) -> None:
    header = path.read_bytes()[:8]
    suffix = path.suffix.lower()
    if suffix == ".pdf" and not header.startswith(b"%PDF-"):
        raise SubmissionError("文件扩展名为 PDF，但文件签名不匹配")
    if suffix == ".docx" and not header.startswith(b"PK"):
        raise SubmissionError("文件扩展名为 DOCX，但文件签名不匹配")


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


def infer_source_metadata(filename: str, text: str) -> dict[str, Any]:
    """Infer a reviewable title only after reading the uploaded document."""
    lines = [line.strip() for line in text.splitlines()[:120] if line.strip()]
    title = ""
    method = "filename_fallback"
    confidence = 0.35
    patterns = (
        (r"^#\+TITLE:\s*(.+?)\s*$", "document_metadata", 0.98),
        (r"^<title>\s*(.+?)\s*</title>$", "html_title", 0.9),
        (r"^#{1,2}\s+(?!-\*-)(.+?)\s*$", "markdown_heading", 0.85),
    )
    # Evidence priority is more important than line order. Mandoku files begin
    # with an editor modeline before their authoritative #+TITLE metadata.
    for pattern, detected_by, score in patterns:
        for line in lines:
            match = re.match(pattern, line, flags=re.IGNORECASE)
            if match:
                title = re.sub(r"\s+", "", match.group(1)).strip("《》")
                method = detected_by
                confidence = score
                break
        if title:
            break
    filename_title = Path(filename).stem.strip()
    if not title:
        quoted = re.search(r"《([^》\r\n]{2,40})》", text[:6000])
        if quoted:
            title = re.sub(r"\s+", "", quoted.group(1))
            method = "quoted_title"
            confidence = 0.68
    if not title:
        title = filename_title or "待确认史料"
    title_key = str.maketrans({"記": "记", "隱": "隐", "義": "义", "鑑": "鉴", "資": "资"})
    if filename_title and title.translate(title_key) == filename_title.translate(title_key):
        title = filename_title
    return {
        "title": title[:120],
        "author": "待定",
        "dynasty_or_period": "待定",
        "edition": "待定",
        "chapter_scope": "全书",
        "source_note": "由可视化平台上传并完成正文解析，书目信息待人工确认。",
        "source_classification": "U_待分类",
        "license_type": "unknown",
        "copyright_confirmed": False,
        "title_detection_method": method,
        "title_confidence": confidence,
    }


def create_local_source_upload(
    store,
    filename: str,
    media_type: str,
    stream: BinaryIO,
    upload_session_id: str = "",
) -> dict[str, Any]:
    provisional_title = Path(filename or "").stem.strip() or "待确认史料"
    row = create_submission(
        store,
        {"contributor_id": "LOCAL_ADMIN"},
        filename,
        media_type,
        stream,
        {
            "title": provisional_title,
            "author": "待定",
            "dynasty_or_period": "待定",
            "edition": "待定",
            "chapter_scope": "全书",
            "source_note": "可视化平台本地上传，等待正文解析。",
            "source_classification": "U_待分类",
            "license_type": "unknown",
            "copyright_confirmed": False,
            "content_suitability_confirmed": False,
        },
        require_rights=False,
        upload_session_id=upload_session_id,
    )
    if row["checks"].get("extraction", {}).get("status") != "passed":
        return row
    upload_path = VAULT_ROOT / row["stored_path"]
    inferred = infer_source_metadata(filename, _extract_text(upload_path))
    catalog_entry = get_source_entry(inferred["title"])
    if catalog_entry:
        inferred.update(
            {
                "author": catalog_entry.get("author") or "待定",
                "dynasty_or_period": catalog_entry.get("period") or "待定",
                "edition": catalog_entry.get("edition") or "待定",
                "source_classification": catalog_entry.get("classification")
                or "U_待分类",
                "license_type": catalog_entry.get("license_type") or "unknown",
                "source_note": catalog_entry.get("bibliographic_note")
                or inferred["source_note"],
            }
        )
    inferred["content_suitability_confirmed"] = False
    return store.update_submission_inference(row["submission_id"], inferred) or row


def confirm_submission_metadata(
    store,
    submission_id: str,
    metadata: dict[str, Any],
    confirmed_by: str = "local_admin",
) -> dict[str, Any]:
    row = store.get_submission(submission_id)
    if not row or row["status"] != "pending_acceptance":
        raise SubmissionError("当前上传记录不能修改解析结果")
    clean = validate_metadata(metadata, require_rights=False)
    inferred = row.get("inferred_metadata") or row["metadata"]
    inferred_title = str(inferred.get("title", ""))
    clean["title_detection_method"] = (
        "manual_override" if clean["title"] != inferred_title else str(
            inferred.get("title_detection_method", "manual_confirmed")
        )
    )
    clean["title_confidence"] = (
        1.0 if clean["title"] == inferred_title else 0.0
    )
    clean["inferred_title"] = inferred_title
    clean["metadata_confirmed"] = True
    updated = store.update_submission_metadata(submission_id, clean, confirmed_by)
    if not updated:
        raise SubmissionError("上传记录不存在")
    return updated


def _registered_source(raw_relative: str, raw_hash: str) -> bool:
    for path in (CONTROL_ROOT / "source_uploads").glob("*.json"):
        try:
            row = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError):
            continue
        if row.get("raw_path") == raw_relative and row.get("raw_hash") == raw_hash:
            return True
    return False


def _candidate_registrations() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for path in sorted((CONTROL_ROOT / "source_uploads").glob("*.json")):
        try:
            row = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(row, dict):
            rows.append({**row, "registry_path": path})
    return rows


def validate_metadata(
    metadata: dict[str, Any],
    *,
    require_rights: bool = True,
) -> dict[str, Any]:
    title = str(metadata.get("title", "")).strip()
    if not title or len(title) > 120 or any(char in title for char in '<>:"/\\|?*'):
        raise SubmissionError("书名为空、过长或包含路径字符")
    classification = str(metadata.get("source_classification", "U_待分类"))
    if classification not in CLASSIFICATIONS:
        raise SubmissionError("史料分类不在允许范围内")
    if require_rights and not bool(metadata.get("copyright_confirmed")):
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
        "copyright_confirmed": bool(metadata.get("copyright_confirmed")),
        "content_suitability_confirmed": bool(
            metadata.get("content_suitability_confirmed", False)
        ),
    }


def create_submission(
    store,
    contributor: dict[str, Any],
    filename: str,
    media_type: str,
    stream: BinaryIO,
    metadata: dict[str, Any],
    *,
    require_rights: bool = True,
    upload_session_id: str = "",
) -> dict[str, Any]:
    clean_metadata = validate_metadata(metadata, require_rights=require_rights)
    with workflow_lock(CONTROL_ROOT / "locks" / "submission_upload.lock"):
        usage = store.submission_usage(
            contributor["contributor_id"],
            datetime.now().strftime("%Y-%m-%d 00:00:00"),
        )
        if usage["daily_files"] >= MAX_DAILY_SUBMISSIONS:
            raise SubmissionError("今日上传次数已达到上限")
        submission_id = "SUB_" + uuid.uuid4().hex[:20].upper()
        safe_name = _safe_filename(filename)
        path = UPLOAD_ROOT / submission_id / safe_name
        size, digest = _copy_limited(stream, path)
        try:
            _validate_file_signature(path)
        except Exception:
            shutil.rmtree(path.parent, ignore_errors=True)
            raise
        if usage["daily_bytes"] + size > MAX_DAILY_UPLOAD_BYTES:
            shutil.rmtree(path.parent, ignore_errors=True)
            raise SubmissionError("今日上传总容量已达到上限")
        if usage["total_bytes"] + size > MAX_TOTAL_UPLOAD_BYTES:
            shutil.rmtree(path.parent, ignore_errors=True)
            raise SubmissionError("上传隔离区总容量已达到上限")
        duplicate = store.duplicate_submission(digest)
        if duplicate:
            shutil.rmtree(path.parent, ignore_errors=True)
            raise SubmissionError(f"文件内容已提交：{duplicate['submission_id']}")
        try:
            defender = scan_file(path)
        except Exception:
            shutil.rmtree(path.parent, ignore_errors=True)
            raise
        try:
            text = _extract_text(path)
            extraction = {
                "status": "passed",
                "characters": len(text),
                "contains_latin": bool(re.search(r"[A-Za-z]", text)),
                "text_hash": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                "quality": _content_quality(text),
            }
        except SubmissionError as exc:
            text = ""
            extraction = {"status": "failed", "reason": str(exc)}
        except Exception:
            shutil.rmtree(path.parent, ignore_errors=True)
            raise
        checks = {
            "defender": defender,
            "extraction": extraction,
            "safe_to_accept": defender["status"] == "passed" and extraction["status"] == "passed",
            "acceptance_allowed": defender["status"] in {"passed", "unavailable"} and extraction["status"] == "passed",
        }
        parser_name, parser_version = _parser_identity(path)
        try:
            return store.create_submission(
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
                "upload_session_id": upload_session_id.strip()[:80],
                "asset_id": _stable_id("SA", digest, 20),
                "inferred_metadata": {},
                "parser_name": parser_name,
                "parser_version": parser_version,
                }
            )
        except Exception:
            shutil.rmtree(path.parent, ignore_errors=True)
            raise


def submission_quota(store, contributor_id: str) -> dict[str, int]:
    usage = store.submission_usage(
        contributor_id,
        datetime.now().strftime("%Y-%m-%d 00:00:00"),
    )
    return {
        **usage,
        "daily_file_limit": MAX_DAILY_SUBMISSIONS,
        "daily_byte_limit": MAX_DAILY_UPLOAD_BYTES,
        "total_byte_limit": MAX_TOTAL_UPLOAD_BYTES,
    }


def acceptance_preview(
    store,
    submission_id: str,
    content_suitability_confirmed: bool = False,
) -> dict[str, Any]:
    row = store.get_submission(submission_id)
    if not row:
        raise SubmissionError("提交记录不存在")
    if row["status"] != "pending_acceptance":
        raise SubmissionError(f"当前状态不能接收：{row['status']}")
    if not row["checks"].get("acceptance_allowed", row["checks"].get("safe_to_accept")):
        raise SubmissionError("机器检查尚未通过")
    if (
        row.get("contributor_id") != "LOCAL_ADMIN"
        and not row["metadata"].get("copyright_confirmed")
    ):
        raise SubmissionError("尚未确认材料处理权利")
    upload_path = VAULT_ROOT / row["stored_path"]
    if not upload_path.is_file():
        raise SubmissionError("隔离区原始文件不存在")
    if hashlib.sha256(upload_path.read_bytes()).hexdigest() != row["file_hash"]:
        raise SubmissionError("隔离区原始文件哈希已变化")
    title = row["metadata"]["title"]
    text = _extract_text(upload_path)
    text_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
    identity = source_identity(
        title,
        str(row["metadata"].get("edition", "待定")),
        text_hash,
        row["file_hash"],
    )
    active = [
        item
        for item in _candidate_registrations()
        if item.get("status", "accepted") not in {"removed", "superseded"}
    ]
    duplicate = next(
        (
            item
            for item in active
            if item.get("text_hash") == text_hash
            and item.get("source_work_id") == identity["source_work_id"]
        ),
        None,
    )
    superseded = next(
        (
            item
            for item in reversed(active)
            if item.get("source_work_id") == identity["source_work_id"]
            and item.get("source_version_id") != identity["source_version_id"]
            and item.get("candidate_status", "new") != "imported"
        ),
        None,
    )
    candidate_relative = (
        f".gigahistoria/candidates/{submission_id}/normalized.txt"
    )
    return {
        "submission_id": submission_id,
        "title": title,
        "file_hash": row["file_hash"],
        "text_hash": text_hash,
        "characters": row["checks"]["extraction"]["characters"],
        "paths": {"candidate_text": candidate_relative},
        **identity,
        "candidate_status": "changed" if superseded else "new",
        "duplicate_of": str(duplicate.get("submission_id", "")) if duplicate else "",
        "supersedes_submission_id": (
            str(superseded.get("submission_id", "")) if superseded else ""
        ),
        "can_execute": duplicate is None,
        "changed": 1,
        "next_step": "史籍拆解 > 批次导入",
    }


def accept_submission(
    store,
    submission_id: str,
    reviewer: str,
    decision_note: str,
    content_suitability_confirmed: bool = False,
) -> dict[str, Any]:
    preview = acceptance_preview(
        store, submission_id, content_suitability_confirmed
    )
    if not preview["can_execute"]:
        raise SubmissionError(
            f"相同正文已经登记：{preview['duplicate_of']}"
        )
    row = store.get_submission(submission_id)
    assert row is not None
    metadata = row["metadata"]
    if content_suitability_confirmed:
        metadata = {
            **metadata,
            "content_suitability_confirmed": True,
            "metadata_confirmed": True,
        }
    upload_path = VAULT_ROOT / row["stored_path"]
    text = _extract_text(upload_path)
    paths = {key: VAULT_ROOT / value for key, value in preview["paths"].items()}
    registry_path = CONTROL_ROOT / "source_uploads" / f"{submission_id}.json"
    transaction_id = "ACCEPT_" + uuid.uuid4().hex[:20].upper()
    snapshot_path = CONTROL_ROOT / "transactions" / f"{transaction_id}.json"
    previous_registry = CONTROL_ROOT / "source_uploads" / f"{preview['supersedes_submission_id']}.json"
    snapshot_files(
        VAULT_ROOT,
        [
            *paths.values(),
            registry_path,
            *([previous_registry] if preview["supersedes_submission_id"] else []),
        ],
        snapshot_path,
    )
    try:
        candidate_path = paths["candidate_text"]
        candidate_path.parent.mkdir(parents=True, exist_ok=True)
        temp = candidate_path.with_suffix(".txt.tmp")
        temp.write_text(text + "\n", encoding="utf-8")
        temp.replace(candidate_path)
        if preview["supersedes_submission_id"] and previous_registry.is_file():
            previous_payload = json.loads(
                previous_registry.read_text(encoding="utf-8-sig")
            )
            previous_payload["status"] = "superseded"
            previous_payload["superseded_by"] = submission_id
            atomic_write_json(previous_registry, previous_payload)
            store.update_submission(
                preview["supersedes_submission_id"], "superseded"
            )
        atomic_write_json(
            registry_path,
            {
                "schema": "gigahistoria.source_upload",
                "schema_version": 1,
                "submission_id": submission_id,
                "title": metadata["title"],
                "candidate_path": preview["paths"]["candidate_text"],
                "text_hash": preview["text_hash"],
                "candidate_file_hash": sha256_file(candidate_path),
                "file_hash": row["file_hash"],
                "original_path": row["stored_path"],
                "original_name": row["original_name"],
                "asset_id": preview["asset_id"],
                "source_work_id": preview["source_work_id"],
                "source_version_id": preview["source_version_id"],
                "supersedes_submission_id": preview["supersedes_submission_id"],
                "metadata": metadata,
                "parser": {
                    "name": row.get("parser_name", ""),
                    "version": row.get("parser_version", ""),
                },
                "quality": row["checks"].get("extraction", {}).get("quality", {}),
                "status": "accepted",
                "registered_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "registered_by": reviewer,
            },
        )
    except Exception:
        restore_snapshot(VAULT_ROOT, snapshot_path)
        raise
    if content_suitability_confirmed:
        store.update_submission_metadata(submission_id, metadata, reviewer)
    store.update_submission_identity(
        submission_id,
        asset_id=preview["asset_id"],
        source_work_id=preview["source_work_id"],
        source_version_id=preview["source_version_id"],
        supersedes_submission_id=preview["supersedes_submission_id"],
    )
    store.update_submission(submission_id, "accepted", reviewer, decision_note, preview["paths"])
    return {
        "submission_id": submission_id,
        "status": "accepted",
        "paths": preview["paths"],
        "candidate_status": preview["candidate_status"],
        "next_step": preview["next_step"],
        "transaction_id": transaction_id,
    }


def removal_preview(store, submission_id: str) -> dict[str, Any]:
    row = store.get_submission(submission_id)
    if not row or row["status"] != "accepted":
        raise SubmissionError("只有已接收的上传候选可以移除")
    candidate = next(
        (
            item
            for item in list_import_candidates()
            if item["candidate_id"] == submission_id
        ),
        None,
    )
    if not candidate:
        raise SubmissionError("候选登记不存在或已经移除")
    imported = candidate["status"] == "imported"
    registry_path = CONTROL_ROOT / "source_uploads" / f"{submission_id}.json"
    try:
        registry = json.loads(registry_path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        registry = {}
    staged = bool(registry.get("candidate_path"))
    previous_submission_id = str(registry.get("supersedes_submission_id", ""))
    previous = next(
        (
            source
            for batch in list_ingestion_batches()
            for source in batch["sources"]
            if source["title"] == candidate["title"]
        ),
        None,
    )
    action = (
        "reactivate_previous_candidate"
        if staged and previous_submission_id
        else "delete_staged_candidate"
        if staged
        else "restore_previous_version"
        if previous
        else "delete_unimported_raw"
    )
    return {
        "submission_id": submission_id,
        "title": candidate["title"],
        "candidate_status": candidate["status"],
        "imported_batch_id": candidate.get("imported_batch_id", ""),
        "action": action,
        "staged": staged,
        "previous_submission_id": previous_submission_id,
        "can_execute": not imported,
        "blocker": (
            f"该版本已进入正式批次 {candidate.get('imported_batch_id') or '未知批次'}，不能硬删除"
            if imported
            else ""
        ),
        "changed": 2,
    }


def remove_accepted_submission(
    store,
    submission_id: str,
    reviewer: str,
    decision_note: str,
) -> dict[str, Any]:
    preview = removal_preview(store, submission_id)
    if not preview["can_execute"]:
        raise SubmissionError(preview["blocker"])
    row = store.get_submission(submission_id)
    assert row is not None
    title = preview["title"]
    registry_path = CONTROL_ROOT / "source_uploads" / f"{submission_id}.json"
    try:
        registry = json.loads(registry_path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        registry = {}
    candidate_path = VAULT_ROOT / str(registry.get("candidate_path", ""))
    previous_submission_id = str(registry.get("supersedes_submission_id", ""))
    previous_registry = (
        CONTROL_ROOT / "source_uploads" / f"{previous_submission_id}.json"
        if previous_submission_id else None
    )
    raw_path = VAULT_ROOT / str(row["accepted_paths"].get("raw", f"raw/{title}.txt"))
    source_profile_path = CONTROL_ROOT / "config" / "source_profiles.json"
    transaction_id = "REMOVE_" + uuid.uuid4().hex[:20].upper()
    snapshot_path = CONTROL_ROOT / "transactions" / f"{transaction_id}.json"
    previous = next(
        (
            source
            for batch in list_ingestion_batches()
            for source in batch["sources"]
            if source["title"] == title
        ),
        None,
    )
    snapshot_files(
        VAULT_ROOT,
        [
            registry_path,
            *([candidate_path] if preview["staged"] else []),
            *([previous_registry] if previous_registry else []),
            *([] if preview["staged"] else [raw_path, source_profile_path]),
        ],
        snapshot_path,
    )
    try:
        registry_path.unlink(missing_ok=True)
        if preview["staged"]:
            if candidate_path.is_file():
                try:
                    candidate_path.resolve().relative_to(
                        (CONTROL_ROOT / "candidates").resolve()
                    )
                except ValueError as exc:
                    raise SubmissionError("候选暂存路径越界，已停止移除") from exc
                shutil.rmtree(candidate_path.parent)
            if previous_registry and previous_registry.is_file():
                previous_payload = json.loads(
                    previous_registry.read_text(encoding="utf-8-sig")
                )
                if previous_payload.get("status") == "superseded":
                    previous_payload["status"] = "accepted"
                    previous_payload.pop("superseded_by", None)
                    atomic_write_json(previous_registry, previous_payload)
                    store.update_submission(previous_submission_id, "accepted")
        elif previous:
            previous_snapshot = VAULT_ROOT / str(previous.get("snapshot_path", ""))
            if not previous_snapshot.is_file():
                raise SubmissionError("上一个正式导入版本快照不存在，已停止移除")
            raw_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(previous_snapshot, raw_path)
        else:
            raw_path.unlink(missing_ok=True)
            if not (VAULT_ROOT / "01_source" / f"{title}.md").exists():
                delete_user_source_entry(title)
    except Exception:
        restore_snapshot(VAULT_ROOT, snapshot_path)
        raise
    store.update_submission(
        submission_id,
        "removed",
        reviewer,
        decision_note or "从史籍拆解候选区移除",
        {},
    )
    return {
        "submission_id": submission_id,
        "status": "removed",
        "title": title,
        "action": preview["action"],
        "transaction_id": transaction_id,
    }


def purge_preview(store, submission_id: str) -> dict[str, Any]:
    row = store.get_submission(submission_id)
    if not row:
        raise SubmissionError("上传记录不存在")
    allowed = {"removed", "rejected", "withdrawn", "machine_check_failed"}
    if row["status"] == "purged":
        raise SubmissionError("该上传文件已经彻底删除")
    if row["status"] not in allowed:
        raise SubmissionError("请先移除候选或驳回提交，再执行彻底删除")
    upload_path = (VAULT_ROOT / row["stored_path"]).resolve()
    try:
        upload_path.relative_to(UPLOAD_ROOT.resolve())
    except ValueError as exc:
        raise SubmissionError("上传文件路径不在隔离区，已停止删除") from exc
    marker = f".gigahistoria/source_uploads/{submission_id}.json"
    snapshots = []
    for path in (CONTROL_ROOT / "transactions").glob("*.json"):
        try:
            payload = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError):
            continue
        if any(item.get("path") == marker for item in payload.get("files", [])):
            snapshots.append(path)
    return {
        "submission_id": submission_id,
        "status": row["status"],
        "can_execute": True,
        "upload_file_present": upload_path.is_file(),
        "transaction_snapshots": len(snapshots),
        "irreversible": True,
        "changed": 1 + int(upload_path.is_file()) + len(snapshots),
    }


def purge_submission_files(store, submission_id: str, reviewer: str) -> dict[str, Any]:
    preview = purge_preview(store, submission_id)
    row = store.get_submission(submission_id)
    assert row is not None
    upload_path = (VAULT_ROOT / row["stored_path"]).resolve()
    upload_directory = upload_path.parent
    marker = f".gigahistoria/source_uploads/{submission_id}.json"
    deleted_snapshots = 0
    if upload_path.is_file():
        upload_path.unlink()
    try:
        upload_directory.relative_to(UPLOAD_ROOT.resolve())
    except ValueError as exc:
        raise SubmissionError("上传隔离目录越界，已停止清理") from exc
    if upload_directory != UPLOAD_ROOT.resolve() and upload_directory.exists():
        shutil.rmtree(upload_directory)
    for path in (CONTROL_ROOT / "transactions").glob("*.json"):
        try:
            payload = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError):
            continue
        if any(item.get("path") == marker for item in payload.get("files", [])):
            path.unlink(missing_ok=True)
            deleted_snapshots += 1
    tombstone = store.purge_submission(submission_id, reviewer)
    if not tombstone:
        raise SubmissionError("上传记录不存在")
    return {
        "submission_id": submission_id,
        "status": "purged",
        "upload_file_deleted": preview["upload_file_present"],
        "transaction_snapshots_deleted": deleted_snapshots,
        "irreversible": True,
    }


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
