import unittest
import tempfile
from pathlib import Path
from unittest.mock import patch

import generate_semantic_assets

from generate_semantic_assets import (
    CorpusRecord,
    add_relation_entity_candidates,
    build_entity_ids,
    entity_type,
    extract_candidates,
    extract_relations,
    load_corpus_records,
)
from vault_io import write_note


def record(name: str, source: str, text: str) -> CorpusRecord:
    return CorpusRecord(
        Path(name), {"source_id": f"[[{source}]]", "chapter_id": "[[ch_1]]"}, "", text,
        source, "項羽本紀", "src_test",
    )


class SemanticAssetTests(unittest.TestCase):
    def test_all_eight_element_dimensions_are_supported(self):
        text = "項王者，春與楚軍擊漢軍於垓下之戰，乘車持劍，拜將軍。"
        kinds = {candidate.kind for candidate in extract_candidates(text)}
        self.assertTrue({"person", "location", "event", "action", "object", "organization", "time", "term"} <= kinds)

    def test_entity_ids_follow_prefix_dynasty_sequence(self):
        row = record("cseg_a.md", "史记", "項王者，與漢王戰於垓下。")
        candidates = {row.path: extract_candidates(row.text)}
        relations = {row.path: extract_relations(row.text)}
        ids = build_entity_ids([row], candidates, relations)
        self.assertTrue(ids[("史记", "person", "項王")].startswith("PER_HAN_"))
        self.assertTrue(all(entity_type(candidate.kind) != "action" for candidate in candidates[row.path] if entity_type(candidate.kind)))

    def test_relation_only_entities_receive_traceable_element_candidates(self):
        text = "項羽至垓下，漢軍圍之。"
        candidates = []
        relations = generate_semantic_assets.extract_relations(text)
        add_relation_entity_candidates(text, candidates, relations)
        self.assertTrue(candidates)
        self.assertTrue(all(candidate.value in text for candidate in candidates))

    def test_simplified_chapter_filter_matches_traditional_title(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source_dir = root / "01_source"
            chapter_dir = root / "03_chapter"
            corpus_dir = root / "05_corpus_segment"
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
                corpus_dir / "cseg_1.md",
                {
                    "type": "corpus_segment",
                    "source_id": "[[史记]]",
                    "chapter_id": "[[ch_1]]",
                    "original_text": "項籍者下相人也",
                },
                "正文",
            )
            with (
                patch.object(generate_semantic_assets, "SOURCE_DIR", source_dir),
                patch.object(generate_semantic_assets, "CHAPTER_DIR", chapter_dir),
                patch.object(generate_semantic_assets, "CORPUS_DIR", corpus_dir),
            ):
                rows = load_corpus_records(
                    source="史记",
                    chapter="项羽本纪",
                )
            self.assertEqual(len(rows), 1)

if __name__ == "__main__":
    unittest.main()
