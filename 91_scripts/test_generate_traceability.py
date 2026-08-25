import hashlib
import unittest
from pathlib import Path

from generate_traceability import (
    SourceRecord,
    base_confidence,
    build_source_file_frontmatter,
    detect_chapters,
    safe_id_part,
    split_corpus_spans,
    split_segments,
)


class TraceabilityTests(unittest.TestCase):
    def test_base_confidence_accepts_source_title_for_evidence_preparation(self):
        self.assertEqual(base_confidence("史记"), "A")

    def test_chapter_and_segment_splitters_remove_transport_metadata(self):
        raw = """#+TITLE: 史記
1.1《五帝本紀》
<pb:page-1>黃帝者，少典之子。

# src: SHIJI 1.2
生而神靈。
"""
        chapters = detect_chapters(raw, "史记")
        self.assertEqual(chapters[0].title, "五帝本紀")
        segments = split_segments(chapters[0].text)
        joined = "\n".join(segments)
        self.assertNotIn("TITLE", joined)
        self.assertNotIn("<pb:", joined)

    def test_commentary_heading_keeps_title_and_historical_chapter_number(self):
        chapters = detect_chapters(
            "五帝本紀第一\n正文甲。\n項羽本紀第七　　　　　　　　史記七\n正文乙。",
            "史记集解",
        )
        self.assertEqual(
            [(chapter.number, chapter.title) for chapter in chapters],
            [(1, "五帝本紀"), (7, "項羽本紀")],
        )

    def test_plain_volume_heading_does_not_reuse_cjk_number_group(self):
        chapters = detect_chapters("卷之一紀第一\n正文。", "汉书")
        self.assertEqual(chapters[0].number, 1)

    def test_corpus_spans_are_quote_aware_and_have_offsets(self):
        text = "項王曰：「諾。且行。」眾皆從之。次日乃發。"
        spans = split_corpus_spans(text)
        self.assertEqual([span.text for span in spans], ["項王曰：「諾。且行。」眾皆從之。", "次日乃發。"])
        self.assertEqual(text[spans[0].start : spans[0].end], spans[0].text)

    def test_sentence_closing_quote_is_not_emitted_as_its_own_unit(self):
        self.assertEqual(
            [span.text for span in split_corpus_spans("非社稷之臣。」")],
            ["非社稷之臣。」"],
        )

    def test_long_unpunctuated_commentary_uses_length_fallback(self):
        text = "甲" * 250
        spans = split_corpus_spans(text)
        self.assertEqual([len(span.text) for span in spans], [120, 120, 10])
        self.assertEqual("".join(span.text for span in spans), text)

    def test_source_file_fields_match_live_schema(self):
        source = SourceRecord(Path("史记.md"), {"type": "source", "title": "史记"}, "")
        fields = build_source_file_frontmatter(source, "raw/史记.txt", 3, "abc")
        live_names = {"file_id", "file_name", "file_path", "file_type", "file_hash", "page_count", "ocr_status", "source_id"}
        self.assertEqual(set(fields) - {"type", "feishu_record_id", "last_sync"}, live_names)
        self.assertEqual(fields["ocr_status"], "not_needed")

    def test_stable_helpers(self):
        self.assertEqual(safe_id_part("SRC_HAN_001"), "src_han_001")
        self.assertEqual(hashlib.sha256("項羽".encode()).hexdigest(), hashlib.sha256("項羽".encode()).hexdigest())


if __name__ == "__main__":
    unittest.main()
