#!/usr/bin/env python3
"""Generate SourceFile, Chapter, Segment, and CorpusSegment notes."""

from __future__ import annotations

import argparse
import os
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from settings import (
    CLASSIFICATION_TO_CONFIDENCE, CONTENT_VERSION, SCHEMA_VERSION, VAULT_ROOT,
    normalize_select_value, normalize_title_key, source_profile,
)
from directory_layout import chapter_path, chapter_record_path, source_file_path
from local_ids import business_id_for
from vault_io import (
    PROTECTED_REVIEW_STATUSES,
    generated_write_note,
    iter_notes,
    note_link,
    parse_frontmatter,
    read_note,
    read_text,
    sha256_file,
    sha256_text,
    write_note,
)


SOURCE_DIR = VAULT_ROOT / "01_source"
RAW_DIR = VAULT_ROOT / "raw"
OUT_SOURCE_FILE = VAULT_ROOT / "02_source_file"
OUT_CHAPTER = VAULT_ROOT / "03_chapter"
OUT_SEGMENT = VAULT_ROOT / "04_segment"
OUT_CORPUS_SEGMENT = VAULT_ROOT / "05_corpus_segment"

PINYIN_SLUGS = {
    "史": "shi", "记": "ji", "記": "ji", "正": "zheng", "义": "yi", "義": "yi",
    "索": "suo", "隐": "yin", "隱": "yin", "集": "ji", "解": "jie", "汉": "han",
    "漢": "han", "书": "shu", "書": "shu", "资": "zi", "資": "zi", "治": "zhi",
    "通": "tong", "鉴": "jian", "鑑": "jian",
}

@dataclass(frozen=True)
class Chapter:
    number: int
    title: str
    text: str


@dataclass(frozen=True)
class SourceRecord:
    path: Path
    fields: dict[str, Any]
    body: str


@dataclass(frozen=True)
class TextSpan:
    text: str
    start: int
    end: int


def safe_id_part(value: str) -> str:
    parts: list[str] = []
    for char in value:
        if char.isascii() and char.isalnum():
            parts.append(char.lower())
        elif char in "-_" or char.isspace():
            parts.append("_")
        elif char in PINYIN_SLUGS:
            parts.append(f"_{PINYIN_SLUGS[char]}_")
        else:
            parts.append("_")
    return re.sub(r"_+", "_", "".join(parts)).strip("_") or "item"


def clean_line(line: str) -> str:
    line = re.sub(r"<pb:[^>]+>", "", line)
    line = re.sub(r"</?sup>", "", line)
    line = re.sub(r"<[^>]+>", "", line)
    line = re.sub(r"\[[A-Za-z0-9][A-Za-z0-9\s,;:._/\-]*\]", "", line)
    line = re.sub(r"#\s*[A-Za-z]+\s*#", "", line)
    line = re.sub(r"/?TD>?", "", line, flags=re.I)
    line = re.sub(
        r"\b(?:alignleft|VALIGNTOP|colspan\d*|caduceus|install|sacrifial|to|the)\b",
        "",
        line,
        flags=re.I,
    )
    line = re.sub(r"[A-Za-z]+[A-Za-z0-9]*", "", line)
    line = re.sub(r"[|>]+", "", line)
    return re.sub(r"[ \t\u3000]+", " ", line).strip()


def is_metadata_line(line: str) -> bool:
    stripped = line.strip()
    return stripped.startswith("#+") or stripped.startswith("# -*-")


def is_locator_line(line: str) -> bool:
    stripped = line.strip()
    return stripped.startswith("# src:") or stripped.startswith("# dating:")


def locator_lines(block: str) -> list[str]:
    return [line.strip() for line in block.splitlines() if is_locator_line(line)]


def text_content(block: str) -> str:
    lines = [clean_line(line) for line in block.splitlines() if not is_locator_line(line)]
    return "\n".join(line for line in lines if line).strip()


def normalize_text(text: str) -> str:
    lines = [clean_line(line) for line in text.splitlines()]
    return "\n".join(line for line in lines if line).strip()


def split_corpus_spans(text: str) -> list[TextSpan]:
    text = normalize_text(text)
    if not text:
        return []
    spans: list[TextSpan] = []
    start = 0
    quote_depth = 0
    open_quotes = {"「", "『", "“", "‘"}
    close_quotes = {"」", "』", "”", "’"}
    sentence_breaks = {"。", "！", "？", "；", "!", "?", ";"}
    clause_breaks = {"，", "：", ",", ":"}
    for index, char in enumerate(text):
        if index < start:
            continue
        if char in open_quotes:
            quote_depth += 1
        elif char in close_quotes and quote_depth:
            quote_depth -= 1
        span_length = index - start + 1
        hard_break = char in sentence_breaks and quote_depth == 0
        clause_break = char in clause_breaks and span_length >= 80 and quote_depth == 0
        line_break = char == "\n" and span_length >= 60 and quote_depth == 0
        length_break = span_length >= 120
        if hard_break or clause_break or line_break or length_break:
            end = index + 1
            while end < len(text) and text[end] in close_quotes:
                end += 1
            unit = text[start:end].strip()
            if unit:
                real_start = text.find(unit, start, end)
                spans.append(TextSpan(unit, real_start, real_start + len(unit)))
            start = end
    tail = text[start:].strip()
    if tail:
        real_start = text.find(tail, start)
        spans.append(TextSpan(tail, real_start, real_start + len(tail)))
    return spans


def split_corpus_units(text: str) -> list[str]:
    return [span.text for span in split_corpus_spans(text)]


def chinese_number(value: str) -> int | None:
    if value.isdigit():
        return int(value)
    digits = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
    if value == "十":
        return 10
    if "十" in value:
        left, right = value.split("十", 1)
        tens = digits.get(left, 1) if left else 1
        ones = digits.get(right, 0) if right else 0
        return tens * 10 + ones
    return digits.get(value)


def detect_chapters(text: str, source_title: str) -> list[Chapter]:
    cleaned = "\n".join(line for line in text.splitlines() if not is_metadata_line(line))
    mandoku = re.compile(r"^\s*(\d+\.\d+)\s*《([^》]+)》\s*$", re.MULTILINE)
    cjk_heading = re.compile(
        r"^\s*([^\n()（）/]{2,24}?(?:本紀|本纪|世家|列傳|列传|書|书|表))"
        r"第([一二三四五六七八九十百千\d]+)(?:\s+.*)?$",
        re.MULTILINE,
    )
    plain = re.compile(r"^\s*(卷[^\n]{1,40}第[^\n]{0,20})\s*$", re.MULTILINE)
    matches = list(mandoku.finditer(cleaned))
    title_group = 2
    number_group: int | None = None
    if not matches:
        matches = list(cjk_heading.finditer(cleaned))
        title_group = 1
        number_group = 2
    if not matches:
        matches = list(plain.finditer(cleaned))
        title_group = 1
        number_group = None
    if not matches:
        fallback = "\n".join(clean_line(line) for line in cleaned.splitlines()).strip()
        return [Chapter(1, source_title, fallback)]
    chapters: list[Chapter] = []
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(cleaned)
        number = (
            chinese_number(match.group(number_group))
            if number_group is not None
            else None
        )
        chapters.append(
            Chapter(
                number or index + 1,
                match.group(title_group).strip(),
                cleaned[match.end() : end].strip(),
            )
        )
    return chapters


def split_segments(text: str, max_chars: int = 1200) -> list[str]:
    blocks: list[str] = []
    current: list[str] = []

    def flush() -> None:
        if not current:
            return
        block = "\n".join(current).strip()
        current.clear()
        if text_content(block):
            blocks.append(block)

    for raw_line in text.splitlines():
        if is_metadata_line(raw_line):
            continue
        if is_locator_line(raw_line):
            if raw_line.strip().startswith("# src:"):
                flush()
            current.append(raw_line.strip())
            continue
        line = clean_line(raw_line)
        if not line:
            flush()
            continue
        current.append(line)
        if sum(len(item) + 1 for item in current) >= max_chars:
            flush()
    flush()

    result: list[str] = []
    for block in blocks:
        if len(block) <= max_chars:
            result.append(block)
            continue
        chunk: list[str] = []
        for line in block.splitlines():
            if chunk and sum(len(item) + 1 for item in chunk) + len(line) > max_chars:
                result.append("\n".join(chunk).strip())
                chunk = []
            chunk.append(line)
        if chunk and text_content("\n".join(chunk)):
            result.append("\n".join(chunk).strip())
    return result


def load_sources() -> list[SourceRecord]:
    records: list[SourceRecord] = []
    for path in sorted(SOURCE_DIR.glob("*.md")):
        fields, body = parse_frontmatter(read_text(path))
        if fields.get("type") == "source":
            records.append(SourceRecord(path, fields, body))
    return records


def filter_sources_and_chapters(
    source: SourceRecord,
    chapters: list[Chapter],
    target_source_title: str | None = None,
    target_chapter_title: str | None = None,
) -> list[Chapter]:
    if target_source_title and source.fields.get("title") != target_source_title:
        return []
    if target_chapter_title:
        target = normalize_title_key(target_chapter_title)
        return [
            chapter
            for chapter in chapters
            if normalize_title_key(chapter.title) == target
        ]
    return chapters


def filter_target_sources_and_chapters(source: SourceRecord, chapters: list[Chapter]) -> list[Chapter]:
    return filter_sources_and_chapters(source, chapters, "史记", "項羽本紀")


def prepare_output(
    source_title: str | None,
    chapter_title: str | None,
    dry_run: bool,
    reset: bool,
    force: bool,
) -> None:
    if dry_run or not reset:
        return
    for directory in [OUT_SOURCE_FILE, OUT_CHAPTER, OUT_SEGMENT, OUT_CORPUS_SEGMENT]:
        directory.mkdir(parents=True, exist_ok=True)
    if chapter_title:
        return
    if source_title is None:
        targets = [
            path
            for directory in [OUT_SOURCE_FILE, OUT_CHAPTER, OUT_SEGMENT, OUT_CORPUS_SEGMENT]
            for path in iter_notes(directory)
        ]
        clear_generated_scope(targets, force)
        return
    profile = source_profile(source_title)
    targets = [
        path
        for directory in [OUT_SOURCE_FILE, OUT_CHAPTER, OUT_SEGMENT, OUT_CORPUS_SEGMENT]
        for path in iter_notes(directory / profile["subdir"])
    ]
    clear_generated_scope(targets, force)


def clear_generated_scope(paths: list[Path], force: bool = False) -> None:
    paths = [path for path in paths if path.exists()]
    protected: list[Path] = []
    for path in paths:
        fields, _ = read_note(path)
        if str(fields.get("review_status", "")) in PROTECTED_REVIEW_STATUSES:
            protected.append(path)
    if protected and not force:
        sample = ", ".join(str(path.relative_to(VAULT_ROOT)) for path in protected[:5])
        raise RuntimeError(
            f"Reset scope contains {len(protected)} reviewed objects; use --force only after "
            f"an explicit backup. Examples: {sample}"
        )
    for path in paths:
        path.unlink(missing_ok=True)


def base_confidence(source: SourceRecord) -> str:
    title = str(source.fields.get("title", source.path.stem))
    classification = source_profile(title)["classification"]
    return CLASSIFICATION_TO_CONFIDENCE.get(classification, "D")


def ingestion_batch_link(source_title: str) -> str:
    candidates: list[tuple[float, Path]] = []
    normalized_title = normalize_title_key(source_title)
    for path in iter_notes(VAULT_ROOT / "00_inbox"):
        fields, _body = read_note(path)
        if fields.get("type") != "ingestion_batch":
            continue
        scope = normalize_title_key(fields.get("source_scope", ""))
        if normalized_title and normalized_title not in scope:
            continue
        candidates.append((path.stat().st_mtime, path))
    if not candidates:
        return ""
    return note_link(max(candidates, key=lambda item: item[0])[1])


def update_source_note(source: SourceRecord, chapter_count: int, dry_run: bool) -> None:
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    fields = dict(source.fields)
    fields["source_id"] = business_id_for(source.path, fields)
    fields["source_classification"] = normalize_select_value(
        "source_classification", fields.get("source_classification", source_profile(str(fields.get("title", "")))["classification"])
    )
    for name in ("source_genre", "sibu_category", "responsibility_type", "language", "license_type", "access_level"):
        fields[name] = normalize_select_value(name, fields.get(name, ""))
    fields["chapter_count"] = chapter_count
    fields["batch_id"] = fields.get("batch_id") or ingestion_batch_link(
        str(fields.get("title", source.path.stem))
    )
    fields["created_at"] = fields.get("created_at") or now
    fields["updated_at"] = now
    fields["schema_version"] = SCHEMA_VERSION
    fields.setdefault("feishu_record_id", "")
    fields.setdefault("last_sync", "")
    write_note(source.path, fields, source.body, dry_run)


def update_ingestion_notes(dry_run: bool) -> None:
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    operator_id = os.environ.get("GIGAHISTORIA_OPERATOR_ID", "").strip()
    operator = [{"id": operator_id}] if operator_id.startswith("ou_") else os.environ.get(
        "USERNAME", "script"
    )
    for path in iter_notes(VAULT_ROOT / "00_inbox"):
        fields, body = read_note(path)
        if fields.get("type") != "ingestion_batch":
            continue
        description = fields.get("description") or fields.get("notes") or ""
        normalized = {
            "type": "ingestion_batch",
            "batch_id": business_id_for(path, fields),
            "batch_name": fields.get("batch_name", ""),
            "source_scope": fields.get("source_scope", ""),
            "status": "completed",
            "imported_at": now,
            "imported_by": fields.get("imported_by") or operator,
            "tool_version": "gigahistoria-traceability/3.0",
            "description": description,
            "schema_version": SCHEMA_VERSION,
            "content_version": CONTENT_VERSION,
            "feishu_record_id": fields.get("feishu_record_id", ""),
            "last_sync": fields.get("last_sync", ""),
        }
        write_note(path, normalized, body, dry_run)


def build_source_file_frontmatter(
    source: SourceRecord, file_path: str, page_count: int | str, file_hash: str
) -> dict[str, Any]:
    fields = {
        "type": "source_file",
        "file_id": "",
        "file_name": Path(file_path).name,
        "file_path": file_path,
        "file_type": "text",
        "file_hash": file_hash,
        "page_count": page_count,
        "ocr_status": "not_needed",
        "source_id": note_link(source.path),
        "feishu_record_id": "",
        "last_sync": "",
    }
    fields["file_id"] = business_id_for(Path(file_path), fields)
    return fields


def generate(
    dry_run: bool = False,
    target_source_title: str | None = None,
    target_chapter_title: str | None = None,
    reset: bool = False,
    force: bool = False,
) -> dict[str, int]:
    counts = {"source_file": 0, "chapter": 0, "segment": 0, "corpus_segment": 0, "missing_raw": 0}
    prepare_output(target_source_title, target_chapter_title, dry_run, reset, force)

    for source in load_sources():
        title = str(source.fields.get("title", source.path.stem))
        if target_source_title and title != target_source_title:
            continue
        raw_path = RAW_DIR / f"{title}.txt"
        if not raw_path.exists():
            counts["missing_raw"] += 1
            continue
        profile = source_profile(title)
        subdir = profile["subdir"]
        raw_text = read_text(raw_path)
        source_file_stem = f"sfile_{subdir}"
        source_file_note = source_file_path(subdir, source_file_stem)
        page_markers = set(re.findall(r"<pb:([^>]+)>", raw_text))
        source_file_fields = build_source_file_frontmatter(
            source, f"raw/{raw_path.name}", len(page_markers) if page_markers else "", sha256_file(raw_path)
        )
        generated_write_note(
            source_file_note,
            source_file_fields,
            f"# SourceFile {raw_path.name}\n\n## Source\n- {note_link(source.path)}",
            dry_run,
            force,
        )
        counts["source_file"] += 1

        detected_chapters = detect_chapters(raw_text, title)
        update_source_note(source, len(detected_chapters), dry_run)
        chapters = filter_sources_and_chapters(
            source,
            detected_chapters,
            target_source_title,
            target_chapter_title,
        )
        for chapter in chapters:
            chapter_stem = f"ch_{subdir}_{chapter.number:04d}"
            if reset and target_chapter_title and not dry_run:
                clear_generated_scope(
                    [
                        chapter_path(subdir, chapter_stem),
                        *iter_notes(OUT_SEGMENT / subdir / chapter_stem),
                        *iter_notes(OUT_CORPUS_SEGMENT / subdir / chapter_stem),
                    ],
                    force,
                )
            chapter_fields = {
                "type": "chapter",
                "chapter_id": chapter_stem,
                "source_id": note_link(source.path),
                "chapter_title": chapter.title,
                "chapter_number": chapter.number,
                "review_status": "draft_ai",
                "schema_version": SCHEMA_VERSION,
                "content_version": CONTENT_VERSION,
                "feishu_record_id": "",
                "last_sync": "",
            }
            preview = normalize_text(chapter.text)[:1200]
            generated_write_note(
                chapter_path(subdir, chapter_stem),
                chapter_fields,
                f"# Chapter {chapter.title}\n\n## Content Preview\n{preview}\n\n## Source\n- {note_link(source.path)}",
                dry_run,
                force,
            )
            counts["chapter"] += 1

            chapter_segment_sequence = 1
            chapter_corpus_sequence = 1
            for block in split_segments(chapter.text):
                original = text_content(block)
                if not original:
                    continue
                normalized = normalize_text(original)
                segment_stem = f"seg_{subdir}_{chapter.number:04d}_{chapter_segment_sequence:04d}"
                locators = locator_lines(block)
                start_locator = locators[0] if locators else f"segment:{chapter_segment_sequence}:0"
                end_locator = locators[-1] if locators else f"segment:{chapter_segment_sequence}:{len(normalized)}"
                segment_fields = {
                    "type": "segment",
                    "segment_id": segment_stem,
                    "source_id": note_link(source.path),
                    "chapter_id": note_link(chapter_stem),
                    "file_id": note_link(source_file_stem),
                    "original_text": original,
                    "normalized_text": normalized,
                    "volume": chapter.title,
                    "page_number": "",
                    "sequence_number": chapter_segment_sequence,
                    "start_locator": start_locator,
                    "end_locator": end_locator,
                    "text_hash": sha256_text(normalized),
                    "review_status": "draft_ai",
                    "schema_version": SCHEMA_VERSION,
                    "content_version": CONTENT_VERSION,
                    "feishu_record_id": "",
                    "last_sync": "",
                }
                generated_write_note(
                    chapter_record_path(
                        "04_segment", subdir, chapter_stem,
                        chapter_segment_sequence, segment_stem,
                    ),
                    segment_fields,
                    f"# Segment {segment_stem}\n\n## Original Text\n{original}\n\n## Normalized Text\n{normalized}\n\n## Locator\n{start_locator}\n{end_locator}",
                    dry_run,
                    force,
                )
                counts["segment"] += 1

                for span in split_corpus_spans(normalized):
                    corpus_stem = f"cseg_{subdir}_{chapter.number:04d}_{chapter_corpus_sequence:05d}"
                    confidence = base_confidence(source)
                    corpus_fields = {
                        "type": "corpus_segment",
                        "corpus_segment_id": corpus_stem,
                        "segment_id": note_link(segment_stem),
                        "source_id": note_link(source.path),
                        "chapter_id": note_link(chapter_stem),
                        "original_text": span.text,
                        "base_confidence": confidence,
                        "final_confidence": confidence,
                        "review_status": "draft_ai",
                        "text_hash": sha256_text(span.text),
                        "sequence_number": chapter_corpus_sequence,
                        "schema_version": SCHEMA_VERSION,
                        "content_version": CONTENT_VERSION,
                        "start_offset": span.start,
                        "end_offset": span.end,
                        "active_assessment_id": "",
                        "feishu_record_id": "",
                        "last_sync": "",
                    }
                    generated_write_note(
                        chapter_record_path(
                            "05_corpus_segment", subdir, chapter_stem,
                            chapter_corpus_sequence, corpus_stem,
                        ),
                        corpus_fields,
                        f"# CorpusSegment {corpus_stem}\n\n## Original Text\n{span.text}\n\n## Links\n- Segment: {note_link(segment_stem)}\n- Source: {note_link(source.path)}\n- Chapter: {note_link(chapter_stem)}",
                        dry_run,
                        force,
                    )
                    counts["corpus_segment"] += 1
                    chapter_corpus_sequence += 1
                chapter_segment_sequence += 1
    update_ingestion_notes(dry_run)
    return counts


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", help="Only generate one source title, for example 史记.")
    parser.add_argument("--chapter", help="Only generate one chapter title.")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--reset",
        action="store_true",
        help="Clear generated records in the selected scope before rebuilding.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Allow reset or overwrite of reviewed records in the selected scope.",
    )
    args = parser.parse_args()
    counts = generate(
        args.dry_run,
        args.source,
        args.chapter,
        args.reset,
        args.force,
    )
    print(("DRY RUN" if args.dry_run else "GENERATED") + ":")
    for key, value in counts.items():
        print(f"  {key}: {value}")


if __name__ == "__main__":
    main()
