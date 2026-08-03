#!/usr/bin/env python3
"""Generate local Element, Entity, Relation, Term, and character assets."""

from __future__ import annotations

import argparse
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from settings import (
    CONTENT_VERSION,
    CONTROL_ROOT,
    SCHEMA_VERSION,
    VAULT_ROOT,
    normalize_title_key,
    source_profile,
)
from directory_layout import global_hashed_path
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
)


SOURCE_DIR = VAULT_ROOT / "01_source"
CHAPTER_DIR = VAULT_ROOT / "03_chapter"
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


@dataclass(frozen=True)
class RelationCandidate:
    from_name: str
    to_name: str
    relation_type: str
    predicate: str
    description: str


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


def load_corpus_records(
    limit: int | None = None,
    source: str | None = None,
    chapter: str | None = None,
) -> list[CorpusRecord]:
    titles, _ = source_metadata()
    chapter_titles = chapter_metadata()
    records: list[CorpusRecord] = []
    for path in iter_notes(CORPUS_DIR):
        fields, body = read_note(path)
        if fields.get("type") != "corpus_segment":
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


def extract_relations(text: str) -> list[RelationCandidate]:
    result: list[RelationCandidate] = []
    subject = re.search(r"([\u3400-\u9fff]{1,4})者", text)
    parent = re.search(r"([\u3400-\u9fff]{1,4})之子", text)
    if subject and parent and subject.group(1) != parent.group(1):
        result.append(RelationCandidate(subject.group(1), parent.group(1), "family", "之子", f"{subject.group(1)}为{parent.group(1)}之子。"))
    for match in re.finditer(r"([\u3400-\u9fff]{1,4})與([\u3400-\u9fff]{1,4})(戰|战)於([\u3400-\u9fff]{1,8}?)(?:之野|。|，)", text):
        result.append(RelationCandidate(match.group(1), match.group(2), "antagonism", match.group(3), f"{match.group(1)}与{match.group(2)}交战。"))
    for match in re.finditer(r"([\u3400-\u9fff]{1,4})(?:居|都|至|徙)(?:於|于)?([\u3400-\u9fff]{1,8}?)(?:。|，)", text):
        result.append(RelationCandidate(match.group(1), match.group(2), "located_at", "居", f"{match.group(1)}位于或到达{match.group(2)}。"))
    seen: set[tuple[str, str, str]] = set()
    unique: list[RelationCandidate] = []
    for relation in result:
        key = (relation.from_name, relation.to_name, relation.relation_type)
        if key not in seen:
            seen.add(key)
            unique.append(relation)
    return unique


def add_relation_entity_candidates(
    text: str,
    candidates: list[Candidate],
    relations: list[RelationCandidate],
) -> None:
    existing = {(candidate.kind, candidate.value) for candidate in candidates}
    for relation in relations:
        required = [
            ("person", relation.from_name),
            (
                "location" if relation.relation_type == "located_at" else "person",
                relation.to_name,
            ),
        ]
        for kind, value in required:
            if (kind, value) in existing:
                continue
            start = text.find(value)
            if start < 0:
                continue
            candidates.append(Candidate(kind, value, start, start + len(value)))
            existing.add((kind, value))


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


def prepare_outputs(dry_run: bool) -> None:
    if dry_run:
        return
    for directory in OUTPUT_DIRS:
        directory.mkdir(parents=True, exist_ok=True)


def reconcile_semantic_outputs(
    records: list[CorpusRecord],
    candidates_by_record: dict[Path, list[Candidate]],
    relations_by_record: dict[Path, list[RelationCandidate]],
    dry_run: bool,
) -> tuple[int, int]:
    expected: set[Path] = set()
    scoped_roots: set[Path] = set()
    for record in records:
        scoped_roots.add(record_output_path(OUT_ELEMENT, record, "_").parent)
        scoped_roots.add(record_output_path(OUT_RELATION, record, "_").parent)
        for index, _candidate in enumerate(candidates_by_record[record.path], 1):
            expected.add(
                record_output_path(
                    OUT_ELEMENT,
                    record,
                    f"el_{record.path.stem}_{index:03d}",
                )
            )
        for index, _relation in enumerate(relations_by_record[record.path], 1):
            expected.add(
                record_output_path(
                    OUT_RELATION,
                    record,
                    f"rel_{record.path.stem}_{index:03d}",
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

    entity_elements: dict[str, list[str]] = defaultdict(list)
    for element_path in iter_notes(OUT_ELEMENT):
        fields, _body = read_note(element_path)
        entity_stem = link_target(fields.get("entity_id"))
        if entity_stem:
            entity_elements[entity_stem].append(note_link(element_path.stem))
    relation_entities: set[str] = set()
    for relation_path in iter_notes(OUT_RELATION):
        fields, _body = read_note(relation_path)
        relation_entities.update(
            value
            for value in (
                link_target(fields.get("from_entity_id")),
                link_target(fields.get("to_entity_id")),
            )
            if value
        )
    for entity_path in iter_notes(OUT_ENTITY):
        fields, body = read_note(entity_path)
        links = sorted(set(entity_elements.get(entity_path.stem, [])))
        if not links and entity_path.stem not in relation_entities:
            if fields.get("review_status") in PROTECTED_REVIEW_STATUSES:
                protected += 1
            else:
                removed += 1
                if not dry_run:
                    entity_path.unlink(missing_ok=True)
            continue
        if fields.get("element_ids", []) != links:
            if fields.get("review_status") in PROTECTED_REVIEW_STATUSES:
                raise RuntimeError(
                    f"Reviewed Entity requires revision before reference rebuild: {entity_path}"
                )
            fields["element_ids"] = links
            if not dry_run:
                generated_write_note(entity_path, fields, body)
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
    records: list[CorpusRecord], candidates_by_record: dict[Path, list[Candidate]], relations_by_record: dict[Path, list[RelationCandidate]]
) -> dict[tuple[str, str, str], str]:
    keys: set[tuple[str, str, str]] = set()
    for record in records:
        for candidate in candidates_by_record[record.path]:
            kind = entity_type(candidate.kind)
            if kind:
                keys.add((record.source_title, kind, candidate.value))
        for relation in relations_by_record[record.path]:
            keys.add((record.source_title, "person", relation.from_name))
            target_type = "location" if relation.relation_type == "located_at" else "person"
            keys.add((record.source_title, target_type, relation.to_name))
    result: dict[tuple[str, str, str], str] = {}
    for source_title, kind, value in keys:
        dynasty = source_profile(source_title)["dynasty"]
        prefix = ENTITY_PREFIX[kind]
        suffix = sha256_text(f"{source_title}|{kind}|{value}")[:8].upper()
        result[(source_title, kind, value)] = f"{prefix}_{dynasty}_{suffix}"
    return result


def write_elements_and_entities(
    records: list[CorpusRecord], candidates_by_record: dict[Path, list[Candidate]], entity_ids: dict[tuple[str, str, str], str], dry_run: bool
) -> tuple[dict[Path, list[tuple[Candidate, str]]], dict[str, list[str]]]:
    elements_by_record: dict[Path, list[tuple[Candidate, str]]] = defaultdict(list)
    entity_elements: dict[str, list[str]] = defaultdict(list)
    for record in records:
        for index, candidate in enumerate(candidates_by_record[record.path], 1):
            stem = f"el_{record.path.stem}_{index:03d}"
            kind = entity_type(candidate.kind)
            entity_id = entity_ids.get((record.source_title, kind, candidate.value), "") if kind else ""
            entity_link = note_link(entity_note_stem(entity_id)) if entity_id else ""
            fields = {
                "type": "element", "element_id": stem, "segment_id": record.fields.get("segment_id", ""),
                "corpus_segment_id": note_link(record.path), "entity_id": entity_link,
                "element_type": candidate.kind, "element_value": candidate.value,
                "review_status": "draft_ai", "schema_version": SCHEMA_VERSION,
                "start_offset": candidate.start, "end_offset": candidate.end,
                "feishu_record_id": "", "last_sync": "",
            }
            generated_write_note(
                record_output_path(OUT_ELEMENT, record, stem), fields,
                f"# Element {candidate.value}\n\n- Type: {candidate.kind}\n- Segment: {fields['segment_id']}\n- CorpusSegment: {fields['corpus_segment_id']}\n- Entity: {entity_link}", dry_run,
            )
            elements_by_record[record.path].append((candidate, stem))
            if entity_id:
                entity_elements[entity_id].append(note_link(stem))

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
    return elements_by_record, entity_elements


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


def write_relations(
    records: list[CorpusRecord], relations_by_record: dict[Path, list[RelationCandidate]],
    elements_by_record: dict[Path, list[tuple[Candidate, str]]], entity_ids: dict[tuple[str, str, str], str], dry_run: bool
) -> dict[Path, list[str]]:
    stems_by_record: dict[Path, list[str]] = defaultdict(list)
    for record in records:
        action_elements = [(candidate, stem) for candidate, stem in elements_by_record[record.path] if candidate.kind == "action"]
        for index, relation in enumerate(relations_by_record[record.path], 1):
            from_id = entity_ids.get((record.source_title, "person", relation.from_name))
            to_kind = "location" if relation.relation_type == "located_at" else "person"
            to_id = entity_ids.get((record.source_title, to_kind, relation.to_name))
            if not from_id or not to_id:
                continue
            source_element = next((stem for candidate, stem in action_elements if candidate.value == relation.predicate), "")
            stem = f"rel_{record.path.stem}_{index:03d}"
            fields = {
                "type": "relation", "relation_id": stem, "source_element_id": note_link(source_element) if source_element else "",
                "action_predicate": relation.predicate, "from_entity_id": note_link(entity_note_stem(from_id)),
                "to_entity_id": note_link(entity_note_stem(to_id)), "relation_type": relation.relation_type,
                "description": relation.description, "confidence": "C", "lunar_year": "", "lunar_month": "",
                "lunar_day": "", "season": "", "celestial": "", "review_status": "draft_ai",
                "content_version": CONTENT_VERSION, "schema_version": SCHEMA_VERSION,
                "feishu_record_id": "", "last_sync": "",
            }
            generated_write_note(
                record_output_path(OUT_RELATION, record, stem), fields,
                f"# Relation {stem}\n\n{relation.description}\n\n- From: {fields['from_entity_id']}\n- To: {fields['to_entity_id']}\n- Predicate: {relation.predicate}", dry_run,
            )
            stems_by_record[record.path].append(stem)
    return stems_by_record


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
    records = load_corpus_records(limit, source, chapter)
    if not records:
        raise RuntimeError("No CorpusSegment records match the requested semantic scope")
    candidates_by_record = {record.path: extract_candidates(record.text) for record in records}
    relations_by_record = {record.path: extract_relations(record.text) for record in records}
    for record in records:
        add_relation_entity_candidates(
            record.text,
            candidates_by_record[record.path],
            relations_by_record[record.path],
        )
    entity_ids = build_entity_ids(records, candidates_by_record, relations_by_record)
    elements_by_record, entity_elements = write_elements_and_entities(records, candidates_by_record, entity_ids, dry_run)
    relation_stems = write_relations(records, relations_by_record, elements_by_record, entity_ids, dry_run)
    removed_stale, protected_stale = reconcile_semantic_outputs(
        records,
        candidates_by_record,
        relations_by_record,
        dry_run,
    )
    counts = {
        "element": sum(len(rows) for rows in elements_by_record.values()),
        "entity": len(entity_ids),
        "relation": sum(len(rows) for rows in relation_stems.values()),
        "term": write_terms(records, elements_by_record, dry_run),
        "external_character": write_external_characters(records, dry_run),
        "removed_stale": removed_stale,
        "protected_stale": protected_stale,
    }
    return counts


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--limit", type=int, help="Limit CorpusSegment records for a quick verification run.")
    parser.add_argument("--source")
    parser.add_argument("--chapter")
    args = parser.parse_args()
    counts = generate(args.dry_run, args.limit, args.source, args.chapter)
    print(("DRY RUN" if args.dry_run else "GENERATED") + ":")
    for key, value in counts.items():
        print(f"  {key}: {value}")


if __name__ == "__main__":
    main()
