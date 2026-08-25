import unittest
import tempfile
from pathlib import Path
from unittest.mock import patch

import generate_semantic_assets

from generate_semantic_assets import (
    Candidate,
    CorpusRecord,
    bind_elements,
    build_entity_ids,
    corpus_split_status,
    entity_type,
    extract_candidates,
    generate_corpus_from_elements,
    load_segment_records,
    split_corpus_spans_with_elements,
    write_element_drafts,
)
from vault_io import read_note, write_note


def record(name: str, source: str, text: str) -> CorpusRecord:
    return CorpusRecord(
        Path(name), {"source_id": f"[[{source}]]", "chapter_id": "[[ch_1]]"}, "", text,
        source, "項羽本紀", "src_test",
    )


class SemanticAssetTests(unittest.TestCase):
    def test_corpus_split_merges_a_boundary_crossed_by_an_element(self):
        text = "項王擊秦。軍遂進。次日還。"
        crossing = Candidate("event", "擊秦。軍遂進", 2, 8)
        spans, merged = split_corpus_spans_with_elements(text, [crossing])
        self.assertEqual([row.text for row in spans], ["項王擊秦。軍遂進。", "次日還。"])
        self.assertEqual(merged, 1)
        self.assertTrue(any(row.start <= crossing.start and crossing.end <= row.end for row in spans))

    def test_corpus_split_keeps_boundaries_between_elements(self):
        text = "項王擊秦。軍遂進。"
        elements = [
            Candidate("action", "擊秦", 2, 4),
            Candidate("action", "遂進", 6, 8),
        ]
        spans, merged = split_corpus_spans_with_elements(text, elements)
        self.assertEqual([row.text for row in spans], ["項王擊秦。", "軍遂進。"])
        self.assertEqual(merged, 0)

    def test_corpus_split_rejects_an_element_with_false_offsets(self):
        with self.assertRaisesRegex(RuntimeError, "does not match"):
            split_corpus_spans_with_elements(
                "項王擊秦。",
                [Candidate("action", "擊楚", 2, 4)],
            )

    def test_b4_corpus_generation_runs_only_after_approved_elements(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source_dir = root / "01_source"
            chapter_dir = root / "03_chapter"
            segment_dir = root / "04_segment"
            corpus_dir = root / "05_corpus_segment"
            element_dir = root / "06_element"
            write_note(source_dir / "src.md", {"type": "source", "title": "史记"}, "")
            write_note(chapter_dir / "ch_1.md", {"type": "chapter", "chapter_title": "項羽本紀"}, "")
            text = "項王擊秦。軍遂進。次日還。"
            segment_path = segment_dir / "src_han_001" / "ch_1" / "seg_src_han_001_0007_0001.md"
            write_note(
                segment_path,
                {
                    "type": "segment", "segment_id": segment_path.stem,
                    "source_id": "[[src]]", "chapter_id": "[[ch_1]]",
                    "normalized_text": text, "review_status": "approved",
                },
                "",
            )
            write_note(
                element_dir / "src_han_001" / "ch_1" / "el_1.md",
                {
                    "type": "element", "element_id": "el_1",
                    "segment_id": f"[[{segment_path.stem}]]",
                    "corpus_segment_id": "", "entity_id": "",
                    "element_type": "event", "element_value": "擊秦。軍遂進",
                    "start_offset": 2, "end_offset": 8,
                    "review_status": "approved",
                },
                "",
            )
            with patch.multiple(
                generate_semantic_assets,
                SOURCE_DIR=source_dir,
                CHAPTER_DIR=chapter_dir,
                SEGMENT_DIR=segment_dir,
                CORPUS_DIR=corpus_dir,
                CONTROL_ROOT=root / ".gigahistoria",
                OUT_ELEMENT=element_dir,
            ):
                counts = generate_corpus_from_elements(False, "史记", "项羽本纪")
                status = corpus_split_status("史记", "项羽本纪")
            rows = sorted(corpus_dir.rglob("*.md"))
            self.assertEqual(counts["corpus_segment"], 2)
            self.assertEqual(counts["merged_boundaries"], 1)
            self.assertTrue(status["current"])
            self.assertEqual(len(rows), 2)
            first, _body = read_note(rows[0])
            self.assertEqual(first["original_text"], "項王擊秦。軍遂進。")
            self.assertEqual(first["segment_id"], f"[[{segment_path.stem}]]")

    def test_only_b2_approved_segments_are_semantic_inputs(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            segment_dir = root / "04_segment"
            for name, status in (("kept", "approved"), ("draft", "draft_ai"), ("rejected", "rejected")):
                write_note(
                    segment_dir / f"{name}.md",
                    {
                        "type": "segment",
                        "segment_id": name,
                        "source_id": "[[史记]]",
                        "chapter_id": "[[ch_1]]",
                        "original_text": name,
                        "normalized_text": name,
                        "review_status": status,
                    },
                    "正文",
                )
            with (
                patch.object(generate_semantic_assets, "SOURCE_DIR", root / "01_source"),
                patch.object(generate_semantic_assets, "CHAPTER_DIR", root / "03_chapter"),
                patch.object(generate_semantic_assets, "SEGMENT_DIR", segment_dir),
            ):
                rows = load_segment_records()
            self.assertEqual([row.path.stem for row in rows], ["kept"])

    def test_b3_element_draft_has_segment_link_but_no_later_stage_links(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            segment_dir = root / "04_segment"
            element_dir = root / "06_element"
            segment_path = segment_dir / "src" / "ch" / "seg_1.md"
            write_note(segment_path, {"type": "segment", "segment_id": "seg_1"}, "")
            row = CorpusRecord(
                segment_path,
                {"type": "segment", "segment_id": "seg_1"},
                "",
                "項籍者",
                "史记",
                "項羽本紀",
                "src",
                "ch",
            )
            with (
                patch.object(generate_semantic_assets, "SEGMENT_DIR", segment_dir),
                patch.object(generate_semantic_assets, "OUT_ELEMENT", element_dir),
            ):
                result = write_element_drafts(
                    [row], {segment_path: extract_candidates(row.text)}, False
                )
            element_path = next(element_dir.rglob("*.md"))
            fields, _body = read_note(element_path)
            self.assertTrue(result[segment_path])
            self.assertEqual(fields["segment_id"], "[[seg_1]]")
            self.assertEqual(fields["corpus_segment_id"], "")
            self.assertEqual(fields["entity_id"], "")
            self.assertTrue(fields["element_id"].startswith("el_seg_1_"))

    def test_b5_binding_uses_approved_corpus_range(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source_dir = root / "01_source"
            chapter_dir = root / "03_chapter"
            segment_dir = root / "04_segment"
            corpus_dir = root / "05_corpus_segment"
            element_dir = root / "06_element"
            write_note(source_dir / "史记.md", {"type": "source", "title": "史记"}, "")
            write_note(chapter_dir / "ch_1.md", {"type": "chapter", "chapter_title": "項羽本紀"}, "")
            write_note(
                segment_dir / "src" / "ch_1" / "seg_1.md",
                {
                    "type": "segment", "segment_id": "seg_1",
                    "source_id": "[[史记]]", "chapter_id": "[[ch_1]]",
                    "original_text": "項籍者。", "normalized_text": "項籍者。",
                    "review_status": "approved",
                },
                "",
            )
            write_note(
                corpus_dir / "src" / "ch_1" / "cseg_1.md",
                {
                    "type": "corpus_segment", "corpus_segment_id": "cseg_1",
                    "segment_id": "[[seg_1]]", "start_offset": 0, "end_offset": 4,
                    "review_status": "approved",
                },
                "",
            )
            element_path = element_dir / "src" / "ch_1" / "el_seg_1_001.md"
            write_note(
                element_path,
                {
                    "type": "element", "element_id": "el_seg_1_001",
                    "segment_id": "[[seg_1]]", "corpus_segment_id": "", "entity_id": "",
                    "element_type": "person", "element_value": "項籍",
                    "start_offset": 0, "end_offset": 2, "review_status": "approved",
                },
                "",
            )
            patches = {
                "SOURCE_DIR": source_dir, "CHAPTER_DIR": chapter_dir,
                "SEGMENT_DIR": segment_dir, "CORPUS_DIR": corpus_dir,
                "OUT_ELEMENT": element_dir, "OUT_ENTITY": root / "07_entity",
                "OUT_RELATION": root / "10_relation", "OUT_TERM": root / "11_term",
                "OUT_EXTERNAL": root / "14_external_character",
                "global_hashed_path": lambda layer, category, stem: root / layer / category / f"{stem}.md",
            }
            with patch.multiple(generate_semantic_assets, **patches):
                counts = bind_elements(False, source="史记", chapter="项羽本纪")
            fields, _body = read_note(element_path)
            self.assertEqual(counts["bound"], 1)
            self.assertEqual(counts["unresolved"], 0)
            self.assertEqual(fields["corpus_segment_id"], "[[cseg_1]]")
            self.assertTrue(fields["entity_id"])

    def test_element_reconciliation_never_touches_entity_or_relation_layers(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            segment_dir = root / "04_segment"
            element_dir = root / "06_element"
            entity_dir = root / "07_entity"
            relation_dir = root / "10_relation"
            segment_path = segment_dir / "src" / "ch" / "seg_1.md"
            row = CorpusRecord(
                segment_path, {"type": "segment"}, "", "項羽擊漢", "史记", "项羽本纪", "src", "ch"
            )
            write_note(element_dir / "src" / "ch" / "old.md", {"type": "element"}, "")
            entity_path = entity_dir / "person" / "ent_1.md"
            relation_path = relation_dir / "src" / "ch" / "rel_1.md"
            write_note(entity_path, {"type": "entity", "entity_id": "PER_1"}, "")
            write_note(relation_path, {"type": "relation", "relation_id": "rel_1"}, "")
            with patch.multiple(
                generate_semantic_assets,
                VAULT_ROOT=root,
                SEGMENT_DIR=segment_dir,
                OUT_ELEMENT=element_dir,
                OUT_ENTITY=entity_dir,
                OUT_RELATION=relation_dir,
                CONTROL_ROOT=root / ".gigahistoria",
            ):
                removed, _protected = generate_semantic_assets.reconcile_semantic_outputs(
                    [row], {segment_path: []}, False
                )
            self.assertEqual(removed, 1)
            self.assertFalse((element_dir / "src" / "ch" / "old.md").exists())
            self.assertTrue(entity_path.exists())
            self.assertTrue(relation_path.exists())

    def test_all_eight_element_dimensions_are_supported(self):
        text = "項王者，春與楚軍擊漢軍於垓下之戰，乘車持劍，拜將軍。"
        kinds = {candidate.kind for candidate in extract_candidates(text)}
        self.assertTrue({"person", "location", "event", "action", "object", "organization", "time", "term"} <= kinds)

    def test_entity_ids_follow_prefix_dynasty_sequence(self):
        row = record("cseg_a.md", "史记", "項王者，與漢王戰於垓下。")
        candidates = {row.path: extract_candidates(row.text)}
        ids = build_entity_ids([row], candidates)
        self.assertTrue(ids[("史记", "person", "項王")].startswith("PER_HAN_"))
        self.assertTrue(all(entity_type(candidate.kind) != "action" for candidate in candidates[row.path] if entity_type(candidate.kind)))

    def test_simplified_chapter_filter_matches_traditional_title(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source_dir = root / "01_source"
            chapter_dir = root / "03_chapter"
            segment_dir = root / "04_segment"
            write_note(
                source_dir / "史记.md",
                {"type": "source", "title": "史记"},
                "来源",
            )
            write_note(
                chapter_dir / "ch_1.md",
                {
                    "type": "chapter",
                    "chapter_id": "ch_1",
                    "chapter_title": "項羽本紀",
                },
                "篇章",
            )
            write_note(
                segment_dir / "seg_1.md",
                {
                    "type": "segment",
                    "segment_id": "seg_1",
                    "source_id": "[[史记]]",
                    "chapter_id": "[[ch_1]]",
                    "original_text": "項籍者下相人也",
                    "normalized_text": "項籍者下相人也",
                    "review_status": "approved",
                },
                "正文",
            )
            with (
                patch.object(generate_semantic_assets, "SOURCE_DIR", source_dir),
                patch.object(generate_semantic_assets, "CHAPTER_DIR", chapter_dir),
                patch.object(generate_semantic_assets, "SEGMENT_DIR", segment_dir),
            ):
                rows = load_segment_records(
                    source="史记",
                    chapter="项羽本纪",
                )
            self.assertEqual(len(rows), 1)

if __name__ == "__main__":
    unittest.main()
