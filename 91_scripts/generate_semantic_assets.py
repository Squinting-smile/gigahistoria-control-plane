#!/usr/bin/env python3
"""Generate local Element, Entity, Relation, Term, and character assets."""

from __future__ import annotations

import argparse
import json
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from settings import (
    CLASSIFICATION_TO_CONFIDENCE,
    CONTENT_VERSION,
    CONTROL_ROOT,
    SCHEMA_VERSION,
    VAULT_ROOT,
    normalize_title_key,
    source_profile,
)
from generate_traceability import TextSpan, split_corpus_spans
from directory_layout import global_hashed_path, part_name
from vault_io import (
    PROTECTED_REVIEW_STATUSES,
    atomic_write_json,
    compact_text,
    generated_write_note,
    iter_notes,
    link_target,
    note_link,
    read_note,
    sha256_text,
    write_note,
)


SOURCE_DIR = VAULT_ROOT / "01_source"
CHAPTER_DIR = VAULT_ROOT / "03_chapter"
SEGMENT_DIR = VAULT_ROOT / "04_segment"
CORPUS_DIR = VAULT_ROOT / "05_corpus_segment"
OUT_ELEMENT = VAULT_ROOT / "06_element"
OUT_ENTITY = VAULT_ROOT / "07_entity"
OUT_RELATION = VAULT_ROOT / "10_relation"
OUT_TERM = VAULT_ROOT / "11_term"
OUT_EXTERNAL = VAULT_ROOT / "14_external_character"
OUTPUT_DIRS = [
    OUT_ELEMENT, OUT_ENTITY, OUT_RELATION, OUT_TERM, OUT_EXTERNAL,
]

TERM_DEFINITIONS = {
    "本紀": ("historiographical", "纪传体史书中记载帝王事迹的体例。"),
    "世家": ("historiographical", "纪传体史书中记载诸侯及重要家族的体例。"),
    "列傳": ("historiographical", "纪传体史书中记载人物事迹的体例。"),
    "太守": ("official_title", "一郡的最高行政长官。"),
    "將軍": ("official_title", "统率军队的高级武职。"),
    "博士": ("official_title", "掌经学传授或议政的官职。"),
    "天子": ("official_title", "古代对最高统治者的称谓。"),
    "諸侯": ("official_title", "受封建国或拥有封地的贵族统治者。"),
    "皇帝": ("official_title", "秦以后最高君主称号。"),
    "亭長": ("official_title", "秦汉基层亭一级治安与行政职官。"),
    "諱": ("ritual", "古代对尊长或君主名讳的避称。"),
}
ACTION_WORDS = ["擊", "击", "破", "戰", "战", "伐", "征", "殺", "杀", "立", "拜", "任", "都", "徙", "攻", "圍", "围", "救", "降", "反", "走", "亡"]
OBJECT_WORDS = ["劍", "剑", "印", "璽", "玺", "鼎", "璧", "舟", "車", "车", "書", "书", "旗", "甲", "兵"]
ORGANIZATION_WORDS = ["楚軍", "楚军", "漢軍", "汉军", "秦軍", "秦军", "朝廷", "諸侯軍", "诸侯军"]
PLACE_SUFFIXES = ["之野", "山", "水", "河", "江", "邑", "陵", "陽", "阳", "陰", "阴", "郡", "縣", "县", "城", "國", "国"]
ENTITY_PREFIX = {
    "person": "PER", "event": "EVE", "location": "LOC", "organization": "ORG",
    "polity": "POL", "economic_context": "ECO", "concept": "CON",
    "object": "OBJ", "time": "TIM",
}


@dataclass(frozen=True)
class Candidate:
    kind: str
    value: str
    start: int
    end: int


@dataclass(frozen=True)
class CorpusRecord:
    path: Path
    fields: dict[str, Any]
    body: str
    text: str
    source_title: str
    chapter_title: str
    source_subdir: str
    chapter_key: str = ""


# Segment and CorpusSegment extraction records share the same in-memory shape.
SegmentRecord = CorpusRecord


def source_metadata() -> tuple[dict[str, str], dict[str, str]]:
    authors: dict[str, str] = {}
    titles: dict[str, str] = {}
    for path in sorted(SOURCE_DIR.glob("*.md")):
        fields, _ = read_note(path)
        if fields.get("type") != "source":
            continue
        title = str(fields.get("title", path.stem))
        titles[path.stem] = title
        authors[path.stem] = str(fields.get("author", ""))
    return titles, authors


def chapter_metadata() -> dict[str, str]:
    result: dict[str, str] = {}
    for path in iter_notes(CHAPTER_DIR):
        fields, _ = read_note(path)
        if fields.get("type") == "chapter":
            result[path.stem] = str(fields.get("chapter_title", path.stem))
    return result


def load_segment_records(
    limit: int | None = None,
    source: str | None = None,
    chapter: str | None = None,
) -> list[SegmentRecord]:
    titles, _ = source_metadata()
    chapter_titles = chapter_metadata()
    records: list[SegmentRecord] = []
    for path in iter_notes(SEGMENT_DIR):
        fields, body = read_note(path)
        if fields.get("type") != "segment":
            continue
        if fields.get("review_status") not in {"approved", "published"}:
            continue
        text = str(
            fields.get("normalized_text") or fields.get("original_text", "")
        ).strip()
        if not text:
            continue
        source_stem = link_target(fields.get("source_id"))
        chapter_stem = link_target(fields.get("chapter_id"))
        source_title = titles.get(source_stem, source_stem)
        chapter_title = chapter_titles.get(chapter_stem, chapter_stem)
        if source and source not in {source_stem, source_title}:
            continue
        if chapter and (
            chapter != chapter_stem
            and normalize_title_key(chapter) != normalize_title_key(chapter_title)
        ):
            continue
        records.append(
            SegmentRecord(
                path, fields, body, text,
                source_title,
                chapter_title,
                source_profile(source_title)["subdir"],
                chapter_stem,
            )
        )
        if limit is not None and len(records) >= limit:
            break
    return records


def load_corpus_records(
    limit: int | None = None,
    source: str | None = None,
    chapter: str | None = None,
) -> list[CorpusRecord]:
    titles, _ = source_metadata()
    chapter_titles = chapter_metadata()
    rejected_segments = set()
    for segment_path in iter_notes(SEGMENT_DIR):
        segment_fields, _segment_body = read_note(segment_path)
        if (
            segment_fields.get("type") == "segment"
            and segment_fields.get("review_status") == "rejected"
        ):
            rejected_segments.update(
                {
                    segment_path.stem,
                    str(segment_fields.get("segment_id", "")),
                }
            )
    records: list[CorpusRecord] = []
    for path in iter_notes(CORPUS_DIR):
        fields, body = read_note(path)
        if fields.get("type") != "corpus_segment":
            continue
        if fields.get("review_status") == "rejected":
            continue
        if link_target(fields.get("segment_id")) in rejected_segments:
            continue
        text = str(fields.get("original_text", "")).strip()
        if not text:
            continue
        source_stem = link_target(fields.get("source_id"))
        chapter_stem = link_target(fields.get("chapter_id"))
        source_title = titles.get(source_stem, source_stem)
        chapter_title = chapter_titles.get(chapter_stem, chapter_stem)
        if source and source not in {source_stem, source_title}:
            continue
        if chapter and (
            chapter != chapter_stem
            and normalize_title_key(chapter) != normalize_title_key(chapter_title)
        ):
            continue
        records.append(
            CorpusRecord(
                path, fields, body, text,
                source_title,
                chapter_title,
                source_profile(source_title)["subdir"],
                chapter_stem,
            )
        )
        if limit is not None and len(records) >= limit:
            break
    return records


def add_matches(candidates: list[Candidate], kind: str, pattern: str, text: str, group: int = 1) -> None:
    for match in re.finditer(pattern, text):
        value = match.group(group)
        start, end = match.span(group)
        if 1 <= len(value) <= 12:
            candidates.append(Candidate(kind, value, start, end))


def extract_candidates(text: str) -> list[Candidate]:
    candidates: list[Candidate] = []
    add_matches(candidates, "person", r"([\u3400-\u9fff]{1,4})者", text)
    add_matches(candidates, "person", r"(?:名曰|名|字|姓)([\u3400-\u9fff]{1,4})", text)
    add_matches(candidates, "person", r"([\u3400-\u9fff]{1,4})之子", text)
    add_matches(candidates, "person", r"(?:王|帝|公|侯|將軍|将军)([\u3400-\u9fff]{1,4})", text)
    suffixes = "|".join(map(re.escape, PLACE_SUFFIXES))
    add_matches(candidates, "location", rf"([\u3400-\u9fff]{{1,6}}(?:{suffixes}))", text)
    add_matches(candidates, "location", r"(?:於|于|至)([\u3400-\u9fff]{1,6}?)(?:。|，|之戰|之战)", text)
    add_matches(candidates, "event", r"([\u3400-\u9fff]{1,8}(?:之戰|之战|之盟|之變|之变|之亂|之乱))", text)
    add_matches(candidates, "time", r"((?:元年|[一二三四五六七八九十百]+年|春|夏|秋|冬|正月|冬十月))", text)
    for kind, words in (("action", ACTION_WORDS), ("object", OBJECT_WORDS), ("organization", ORGANIZATION_WORDS), ("term", TERM_DEFINITIONS)):
        for word in words:
            for match in re.finditer(re.escape(word), text):
                candidates.append(Candidate(kind, word, match.start(), match.end()))

    seen: set[tuple[str, str, int]] = set()
    result: list[Candidate] = []
    for candidate in sorted(candidates, key=lambda item: (item.start, item.end, item.kind, item.value)):
        key = (candidate.kind, candidate.value, candidate.start)
        if key in seen or not compact_text(candidate.value):
            continue
        seen.add(key)
        result.append(candidate)
    return result


def entity_type(candidate_kind: str) -> str | None:
    return {
        "person": "person", "location": "location", "event": "event",
        "object": "object", "organization": "organization", "time": "time",
    }.get(candidate_kind)


def entity_note_stem(entity_id: str) -> str:
    return f"ent_{entity_id.lower()}"


def record_output_path(root: Path, record: CorpusRecord, stem: str) -> Path:
    relative_parent = record.path.relative_to(CORPUS_DIR).parent
    return root / relative_parent / f"{stem}.md"


def segment_output_path(root: Path, record: SegmentRecord, stem: str) -> Path:
    relative_parent = record.path.relative_to(SEGMENT_DIR).parent
    return root / relative_parent / f"{stem}.md"


def prepare_outputs(dry_run: bool) -> None:
    if dry_run:
        return
    for directory in OUTPUT_DIRS:
        directory.mkdir(parents=True, exist_ok=True)


def reconcile_semantic_outputs(
    records: list[CorpusRecord],
    candidates_by_record: dict[Path, list[Candidate]],
    dry_run: bool,
) -> tuple[int, int]:
    expected: set[Path] = set()
    scoped_roots: set[Path] = set()
    for record in records:
        scoped_roots.add(segment_output_path(OUT_ELEMENT, record, "_").parent)
        for index, _candidate in enumerate(candidates_by_record[record.path], 1):
            expected.add(
                segment_output_path(
                    OUT_ELEMENT,
                    record,
                    f"el_{record.path.stem}_{index:03d}",
                )
            )
    removed = 0
    protected = 0
    stale_rows: list[dict[str, str]] = []
    for root in sorted(scoped_roots):
        for path in iter_notes(root):
            if path in expected:
                continue
            fields, _body = read_note(path)
            if fields.get("review_status") in PROTECTED_REVIEW_STATUSES:
                protected += 1
                stale_rows.append(
                    {
                        "path": path.relative_to(VAULT_ROOT).as_posix(),
                        "action": "protected",
                    }
                )
                continue
            removed += 1
            stale_rows.append(
                {
                    "path": path.relative_to(VAULT_ROOT).as_posix(),
                    "action": "removed",
                }
            )
            if not dry_run:
                path.unlink(missing_ok=True)

    if not dry_run:
        run_id = sha256_text(
            "|".join(sorted(path.relative_to(VAULT_ROOT).as_posix() for path in expected))
        )[:20]
        atomic_write_json(
            CONTROL_ROOT / "generation_runs" / "semantic" / f"SEM_{run_id}.json",
            {
                "schema": "gigahistoria.semantic_generation_run",
                "schema_version": 1,
                "expected_paths": [
                    path.relative_to(VAULT_ROOT).as_posix()
                    for path in sorted(expected)
                ],
                "stale": stale_rows,
            },
        )
    return removed, protected


def build_entity_ids(
    records: list[CorpusRecord],
    candidates_by_record: dict[Path, list[Candidate]],
) -> dict[tuple[str, str, str], str]:
    keys: set[tuple[str, str, str]] = set()
    for record in records:
        for candidate in candidates_by_record[record.path]:
            kind = entity_type(candidate.kind)
            if kind:
                keys.add((record.source_title, kind, candidate.value))
    result: dict[tuple[str, str, str], str] = {}
    for source_title, kind, value in keys:
        dynasty = source_profile(source_title)["dynasty"]
        prefix = ENTITY_PREFIX[kind]
        suffix = sha256_text(f"{source_title}|{kind}|{value}")[:8].upper()
        result[(source_title, kind, value)] = f"{prefix}_{dynasty}_{suffix}"
    return result


def write_element_drafts(
    records: list[SegmentRecord],
    candidates_by_record: dict[Path, list[Candidate]],
    dry_run: bool,
) -> dict[Path, list[tuple[Candidate, str]]]:
    elements_by_record: dict[Path, list[tuple[Candidate, str]]] = defaultdict(list)
    for record in records:
        for index, candidate in enumerate(candidates_by_record[record.path], 1):
            stem = f"el_{record.path.stem}_{index:03d}"
            fields = {
                "type": "element", "element_id": stem,
                "segment_id": note_link(record.path),
                "corpus_segment_id": "", "entity_id": "",
                "element_type": candidate.kind, "element_value": candidate.value,
                "review_status": "draft_ai", "schema_version": SCHEMA_VERSION,
                "start_offset": candidate.start, "end_offset": candidate.end,
                "feishu_record_id": "", "last_sync": "",
            }
            generated_write_note(
                segment_output_path(OUT_ELEMENT, record, stem), fields,
                f"# Element {candidate.value}\n\n- Type: {candidate.kind}\n- Segment: {fields['segment_id']}\n- CorpusSegment: \n- Entity: ", dry_run,
            )
            elements_by_record[record.path].append((candidate, stem))
    return elements_by_record


def _element_stage_status(fields: dict[str, Any], stage: str) -> str:
    raw = fields.get("stage_review_statuses", "")
    if isinstance(raw, str) and raw:
        try:
            statuses = json.loads(raw)
        except json.JSONDecodeError:
            statuses = {}
    elif isinstance(raw, dict):
        statuses = raw
    else:
        statuses = {}
    if stage == "B5_element_bind":
        return str(statuses.get(stage, "unreviewed"))
    return str(statuses.get(stage, fields.get("review_status", "")))


def load_reviewed_elements(
    records: list[SegmentRecord],
) -> dict[Path, list[tuple[Candidate, str, Path, dict[str, Any], str]]]:
    records_by_segment = {record.path.stem: record for record in records}
    grouped: dict[Path, list[tuple[Candidate, str, Path, dict[str, Any], str]]] = defaultdict(list)
    for path in iter_notes(OUT_ELEMENT):
        fields, body = read_note(path)
        if fields.get("type") != "element" or fields.get("review_status") not in {"approved", "published"}:
            continue
        segment_stem = link_target(fields.get("segment_id"))
        record = records_by_segment.get(segment_stem)
        if not record:
            continue
        try:
            start = int(fields.get("start_offset"))
            end = int(fields.get("end_offset"))
        except (TypeError, ValueError):
            continue
        candidate = Candidate(
            str(fields.get("element_type", "")),
            str(fields.get("element_value", "")),
            start,
            end,
        )
        grouped[record.path].append((candidate, path.stem, path, fields, body))
    return grouped


def split_corpus_spans_with_elements(
    text: str,
    elements: list[Candidate],
) -> tuple[list[TextSpan], int]:
    """Keep sentence boundaries unless they cut through an approved Element."""
    spans = split_corpus_spans(text)
    if not spans:
        return [], 0
    for element in elements:
        if element.start < 0 or element.end > len(text) or element.start >= element.end:
            raise RuntimeError(
                f"Element offset is outside its Segment: {element.value} "
                f"[{element.start}, {element.end})"
            )
        if text[element.start:element.end] != element.value:
            raise RuntimeError(
                f"Element text does not match its Segment offsets: {element.value}"
            )
    merged: list[TextSpan] = []
    current = spans[0]
    merged_boundaries = 0
    for following in spans[1:]:
        crosses_boundary = any(
            element.start < current.end and element.end > following.start
            for element in elements
        )
        if crosses_boundary:
            current = TextSpan(
                text[current.start:following.end],
                current.start,
                following.end,
            )
            merged_boundaries += 1
        else:
            merged.append(current)
            current = following
    merged.append(current)
    uncovered = [
        element for element in elements
        if not any(
            span.start <= element.start and element.end <= span.end
            for span in merged
        )
    ]
    if uncovered:
        raise RuntimeError(
            f"{len(uncovered)} approved Element(s) cannot fit in one CorpusSegment"
        )
    return merged, merged_boundaries


def _corpus_split_hash(
    records: list[SegmentRecord],
    reviewed: dict[Path, list[tuple[Candidate, str, Path, dict[str, Any], str]]],
) -> str:
    rows = []
    for record in sorted(records, key=lambda row: row.path.as_posix()):
        rows.append(f"segment|{record.path.stem}|{sha256_text(record.text)}")
        for candidate, stem, _path, _fields, _body in sorted(
            reviewed.get(record.path, []),
            key=lambda row: (row[0].start, row[0].end, row[1]),
        ):
            rows.append(
                f"element|{stem}|{candidate.kind}|{candidate.start}|"
                f"{candidate.end}|{candidate.value}"
            )
    return sha256_text("\n".join(rows))


def _corpus_split_marker(source: str, chapter: str) -> Path:
    key = sha256_text(
        f"{normalize_title_key(source)}|{normalize_title_key(chapter)}"
    )[:20]
    return CONTROL_ROOT / "generation_runs" / "corpus_split" / f"COR_{key}.json"


def corpus_split_status(source: str, chapter: str) -> dict[str, Any]:
    marker_path = _corpus_split_marker(source, chapter)
    if not marker_path.exists():
        return {"current": False, "source": source, "chapter": chapter}
    try:
        marker = json.loads(marker_path.read_text(encoding="utf-8"))
        records = load_segment_records(None, source, chapter)
        reviewed = load_reviewed_elements(records)
        actual_count = len(load_corpus_records(None, source, chapter))
    except (OSError, ValueError, json.JSONDecodeError):
        return {"current": False, "source": source, "chapter": chapter}
    current = (
        bool(records)
        and marker.get("input_hash") == _corpus_split_hash(records, reviewed)
        and int(marker.get("corpus_segment", -1)) == actual_count
    )
    return {**marker, "current": current, "actual_count": actual_count}


def generate_corpus_from_elements(
    dry_run: bool = False,
    source: str | None = None,
    chapter: str | None = None,
    spans_by_segment: dict[str, list[TextSpan]] | None = None,
    model_run_id: str = "",
) -> dict[str, int]:
    """Generate B4 drafts after B3, using approved Element spans as hard constraints."""
    if not source or not chapter:
        raise RuntimeError("CorpusSegment 切分必须锁定史籍和篇章")
    records = load_segment_records(None, source, chapter)
    if not records:
        raise RuntimeError("No approved Segment records match the CorpusSegment scope")
    reviewed = load_reviewed_elements(records)
    input_hash = _corpus_split_hash(records, reviewed)
    approved_element_count = sum(len(rows) for rows in reviewed.values())
    if not approved_element_count:
        raise RuntimeError("No B3-approved Element records match the CorpusSegment scope")

    for rows in reviewed.values():
        for _candidate, _stem, path, fields, _body in rows:
            if fields.get("corpus_segment_id"):
                raise RuntimeError(
                    f"Element is already bound; reset the unreviewed B5 output before re-splitting: {path}"
                )
            if _element_stage_status(fields, "B5_element_bind") in PROTECTED_REVIEW_STATUSES:
                raise RuntimeError(
                    f"Reviewed B5 binding prevents CorpusSegment re-splitting: {path}"
                )

    grouped: dict[tuple[str, str], list[SegmentRecord]] = defaultdict(list)
    for record in records:
        grouped[(record.source_subdir, record.chapter_key)].append(record)

    expected: set[Path] = set()
    counts = {
        "corpus_segment": 0,
        "approved_elements": approved_element_count,
        "merged_boundaries": 0,
        "removed_stale": 0,
    }
    for (subdir, chapter_key), chapter_records in sorted(grouped.items()):
        chapter_records.sort(key=lambda row: row.path.as_posix())
        corpus_root = CORPUS_DIR / subdir / chapter_key
        existing = list(iter_notes(corpus_root))
        protected = []
        for path in existing:
            fields, _body = read_note(path)
            if fields.get("review_status") in PROTECTED_REVIEW_STATUSES:
                protected.append(path)
        if protected:
            raise RuntimeError(
                f"CorpusSegment scope already contains {len(protected)} reviewed object(s); "
                "reviewed B4 data cannot be regenerated"
            )

        sequence = 1
        confidence = CLASSIFICATION_TO_CONFIDENCE.get(
            source_profile(chapter_records[0].source_title)["classification"],
            "D",
        )
        for record in chapter_records:
            elements = [row[0] for row in reviewed.get(record.path, [])]
            if spans_by_segment is None:
                spans, merged_count = split_corpus_spans_with_elements(record.text, elements)
            else:
                if record.path.stem not in spans_by_segment:
                    raise RuntimeError(
                        f"Missing verified CorpusSegment split for {record.path.stem}"
                    )
                spans = spans_by_segment[record.path.stem]
                merged_count = 0
            counts["merged_boundaries"] += merged_count
            for span in spans:
                chapter_number = re.search(r"_(\d{4})_\d{4}$", record.path.stem)
                if not chapter_number:
                    raise RuntimeError(f"Cannot derive chapter number from Segment: {record.path}")
                corpus_stem = f"cseg_{subdir}_{chapter_number.group(1)}_{sequence:05d}"
                path = corpus_root / part_name(sequence) / f"{corpus_stem}.md"
                expected.add(path)
                fields = {
                    "type": "corpus_segment",
                    "corpus_segment_id": corpus_stem,
                    "segment_id": note_link(record.path.stem),
                    "source_id": record.fields.get("source_id", ""),
                    "chapter_id": record.fields.get("chapter_id", ""),
                    "original_text": span.text,
                    "base_confidence": confidence,
                    "final_confidence": confidence,
                    "review_status": "draft_ai",
                    "text_hash": sha256_text(span.text),
                    "sequence_number": sequence,
                    "schema_version": SCHEMA_VERSION,
                    "content_version": CONTENT_VERSION,
                    "start_offset": span.start,
                    "end_offset": span.end,
                    "active_assessment_id": "",
                    "feishu_record_id": "",
                    "last_sync": "",
                }
                body = (
                    f"# CorpusSegment {corpus_stem}\n\n## Original Text\n{span.text}\n\n## Links\n"
                    f"- Segment: {note_link(record.path.stem)}\n"
                    f"- Source: {fields['source_id']}\n- Chapter: {fields['chapter_id']}"
                )
                generated_write_note(path, fields, body, dry_run)
                counts["corpus_segment"] += 1
                sequence += 1
        for path in existing:
            if path not in expected:
                counts["removed_stale"] += 1
                if not dry_run:
                    path.unlink(missing_ok=True)
    if not dry_run:
        atomic_write_json(
            _corpus_split_marker(source, chapter),
            {
                "schema": "gigahistoria.corpus_split_run",
                "schema_version": 1,
                "source": source,
                "chapter": chapter,
                "input_hash": input_hash,
                "corpus_segment": counts["corpus_segment"],
                "approved_elements": counts["approved_elements"],
                "merged_boundaries": counts["merged_boundaries"],
                "generation_method": "dual_model" if model_run_id else "deterministic",
                "model_run_id": model_run_id,
                "completed_at": datetime.now().isoformat(timespec="seconds"),
            },
        )
    return counts


def _approved_corpus_by_segment() -> dict[str, list[tuple[Path, dict[str, Any]]]]:
    grouped: dict[str, list[tuple[Path, dict[str, Any]]]] = defaultdict(list)
    for path in iter_notes(CORPUS_DIR):
        fields, _body = read_note(path)
        if fields.get("type") != "corpus_segment":
            continue
        if fields.get("review_status") not in {"approved", "published"}:
            continue
        grouped[link_target(fields.get("segment_id"))].append((path, fields))
    return grouped


def write_entities(
    entity_ids: dict[tuple[str, str, str], str],
    entity_elements: dict[str, list[str]],
    dry_run: bool,
) -> None:

    reverse = {value: key for key, value in entity_ids.items()}
    for entity_id in sorted(reverse):
        element_links = entity_elements.get(entity_id, [])
        source_title, kind, value = reverse[entity_id]
        fields = {
            "type": "entity", "entity_id": entity_id, "canonical_name": value, "aliases": "",
            "entity_type": kind, "description": f"由原文要素自动聚合的{kind}候选：{value}。",
            "disambiguation_note": "自动聚合候选，跨篇章同名对象需在 B11 阶段复核。",
            "element_ids": sorted(set(element_links)), "lunar_year": value if kind == "time" else "",
            "lunar_month": "", "lunar_day": "", "season": value if value in {"春", "夏", "秋", "冬"} else "",
            "celestial": "", "review_status": "draft_ai", "content_version": CONTENT_VERSION,
            "schema_version": SCHEMA_VERSION, "feishu_record_id": "", "last_sync": "",
        }
        generated_write_note(
            global_hashed_path("07_entity", kind, entity_note_stem(entity_id)), fields,
            f"# Entity {value}\n\n## Description\n{fields['description']}\n\n## Elements\n" + "\n".join(f"- {link}" for link in fields["element_ids"]), dry_run,
        )


def bind_elements(
    dry_run: bool = False,
    limit: int | None = None,
    source: str | None = None,
    chapter: str | None = None,
) -> dict[str, int]:
    records = load_segment_records(limit, source, chapter)
    if not records:
        raise RuntimeError("No approved Segment records match the requested binding scope")
    reviewed = load_reviewed_elements(records)
    if not any(reviewed.values()):
        raise RuntimeError("No B3-approved Element records match the requested binding scope")
    corpus_by_segment = _approved_corpus_by_segment()
    bound_elements: dict[Path, list[tuple[Candidate, str]]] = defaultdict(list)
    bound_rows: list[
        tuple[SegmentRecord, Path, dict[str, Any], str, Path, Candidate, str]
    ] = []
    unresolved = 0
    for record in records:
        for candidate, stem, path, fields, body in reviewed.get(record.path, []):
            matches = []
            for corpus_path, corpus_fields in corpus_by_segment.get(record.path.stem, []):
                try:
                    corpus_start = int(corpus_fields.get("start_offset"))
                    corpus_end = int(corpus_fields.get("end_offset"))
                except (TypeError, ValueError):
                    continue
                if corpus_start <= candidate.start and candidate.end <= corpus_end:
                    matches.append(corpus_path)
            if len(matches) != 1:
                unresolved += 1
                if _element_stage_status(fields, "B5_element_bind") == "approved":
                    raise RuntimeError(
                        f"Approved B5 Element no longer has one valid CorpusSegment: {path}"
                    )
                fields["corpus_segment_id"] = ""
                fields["entity_id"] = ""
                if not dry_run:
                    write_note(
                        path,
                        fields,
                        f"# Element {candidate.value}\n\n- Type: {candidate.kind}\n"
                        f"- Segment: {fields['segment_id']}\n- CorpusSegment: \n- Entity: ",
                    )
                continue
            bound_rows.append(
                (record, path, fields, body, matches[0], candidate, stem)
            )
            bound_elements[record.path].append((candidate, stem))

    entity_ids = build_entity_ids(
        records,
        {
            record.path: [candidate for candidate, _stem in bound_elements[record.path]]
            for record in records
        },
    )
    entity_elements: dict[str, list[str]] = defaultdict(list)
    for record, path, fields, body, corpus_path, candidate, stem in bound_rows:
        kind = entity_type(candidate.kind)
        entity_id = entity_ids.get((record.source_title, kind, candidate.value), "") if kind else ""
        corpus_link = note_link(corpus_path)
        entity_link = note_link(entity_note_stem(entity_id)) if entity_id else ""
        if _element_stage_status(fields, "B5_element_bind") == "approved" and (
            fields.get("corpus_segment_id") != corpus_link
            or fields.get("entity_id", "") != entity_link
        ):
            raise RuntimeError(f"Refusing to change an approved B5 binding: {path}")
        fields["corpus_segment_id"] = corpus_link
        fields["entity_id"] = entity_link
        next_body = (
            f"# Element {candidate.value}\n\n- Type: {candidate.kind}\n"
            f"- Segment: {fields['segment_id']}\n- CorpusSegment: {corpus_link}\n"
            f"- Entity: {entity_link}"
        )
        if not dry_run:
            write_note(path, fields, next_body)
        if entity_id:
            entity_elements[entity_id].append(note_link(stem))

    write_entities(entity_ids, entity_elements, dry_run)
    return {
        "bound": len(bound_rows),
        "unresolved": unresolved,
        "entity": len(entity_ids),
        "term": write_terms(records, bound_elements, dry_run),
        "external_character": write_external_characters(records, dry_run),
    }


def ngrams(text: str, size: int = 4, limit: int = 32) -> list[str]:
    compact = compact_text(text)
    if len(compact) < size:
        return [compact] if compact else []
    grams = list(dict.fromkeys(compact[i : i + size] for i in range(len(compact) - size + 1)))
    if len(grams) <= limit:
        return grams
    step = max(1, len(grams) // limit)
    return grams[::step][:limit]


def downgrade(confidence: str, levels: int) -> str:
    grades = ["S", "A", "B", "C", "D"]
    try:
        return grades[min(len(grades) - 1, grades.index(confidence) + levels)]
    except ValueError:
        return "D"


def write_terms(records: list[CorpusRecord], elements_by_record: dict[Path, list[tuple[Candidate, str]]], dry_run: bool) -> int:
    grouped: dict[str, dict[str, Any]] = defaultdict(lambda: {"sources": set(), "elements": []})
    for record in records:
        for candidate, stem in elements_by_record[record.path]:
            if candidate.kind != "term":
                continue
            grouped[candidate.value]["sources"].add(record.fields.get("source_id", ""))
            grouped[candidate.value]["elements"].append(note_link(stem))
    for term, data in sorted(grouped.items()):
        category, definition = TERM_DEFINITIONS.get(term, ("historiographical", "自动识别术语，需审核定义。"))
        stem = f"term_{sha256_text(term)[:10]}"
        fields = {
            "type": "term", "term_id": stem, "canonical_zh": term, "aliases": "",
            "term_category": category, "definition": definition,
            "usage_context": "从史籍语料中的原文用例自动抽取。", "source_ids": sorted(data["sources"]),
            "source_element_id": data["elements"][0] if data["elements"] else "",
            "review_status": "draft_ai", "content_version": CONTENT_VERSION, "schema_version": SCHEMA_VERSION,
            "feishu_record_id": "", "last_sync": "",
        }
        generated_write_note(
            global_hashed_path("11_term", category, stem),
            fields,
            f"# Term {term}\n\n## Definition\n{definition}",
            dry_run,
        )
    return len(grouped)


def write_external_characters(records: list[CorpusRecord], dry_run: bool) -> int:
    occurrences: dict[tuple[str, str], tuple[CorpusRecord, int]] = {}
    for record in records:
        for index, char in enumerate(record.text):
            code = ord(char)
            is_external = char == "〓" or 0xE000 <= code <= 0xF8FF or 0x20000 <= code <= 0x323AF
            if is_external:
                occurrences.setdefault((record.source_title, char), (record, index))
    for seq, ((source_title, char), (record, position)) in enumerate(sorted(occurrences.items()), 1):
        stem = f"ext_{sha256_text(source_title + char)[:10]}"
        codepoint = f"U+{ord(char):04X}"
        fields = {
            "type": "external_character", "ext_char_id": stem,
            "char_type": "unencoded" if char == "〓" or 0xE000 <= ord(char) <= 0xF8FF else "rare",
            "internal_seq": f"{seq:06d}", "position": f"{record.path.stem}:{position}",
            "character_desc": unicodedata.name(char, "未命名字符"), "substitute_char": char,
            "unicode_codepoint": codepoint, "source_id": record.fields.get("source_id", ""),
            "created_at": "", "schema_version": SCHEMA_VERSION,
            "feishu_record_id": "", "last_sync": "",
        }
        generated_write_note(
            global_hashed_path("14_external_character", record.source_subdir, stem),
            fields,
            f"# ExternalCharacter {codepoint}\n\n{fields['character_desc']}",
            dry_run,
        )
    return len(occurrences)


def generate(
    dry_run: bool = False,
    limit: int | None = None,
    source: str | None = None,
    chapter: str | None = None,
) -> dict[str, int]:
    prepare_outputs(dry_run)
    records = load_segment_records(limit, source, chapter)
    if not records:
        raise RuntimeError("No B2-approved Segment records match the requested Element scope")
    candidates_by_record = {record.path: extract_candidates(record.text) for record in records}
    elements_by_record = write_element_drafts(records, candidates_by_record, dry_run)
    removed_stale, protected_stale = reconcile_semantic_outputs(
        records,
        candidates_by_record,
        dry_run,
    )
    counts = {
        "element": sum(len(rows) for rows in elements_by_record.values()),
        "removed_stale": removed_stale,
        "protected_stale": protected_stale,
    }
    return counts


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bind", action="store_true", help="Bind B3-approved Elements after B4 review.")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--limit", type=int, help="Limit CorpusSegment records for a quick verification run.")
    parser.add_argument("--source")
    parser.add_argument("--chapter")
    args = parser.parse_args()
    operation = bind_elements if args.bind else generate
    counts = operation(args.dry_run, args.limit, args.source, args.chapter)
    print(("DRY RUN" if args.dry_run else "GENERATED") + ":")
    for key, value in counts.items():
        print(f"  {key}: {value}")


if __name__ == "__main__":
    main()
