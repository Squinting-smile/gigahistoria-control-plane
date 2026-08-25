import unittest
from pathlib import Path
from unittest.mock import patch

import corpus_ai_workflow
from corpus_ai_workflow import CorpusAIError, run_ai_corpus_split, validate_model_partition
from element_ai_workflow import ModelResponse
from generate_semantic_assets import Candidate, SegmentRecord


class CorpusAIWorkflowTests(unittest.TestCase):
    def test_verified_partition_must_cover_the_segment_exactly(self):
        text = "項王擊秦。軍遂進。"
        spans = validate_model_partition(
            text,
            [{"text": "項王擊秦。"}, {"text": "軍遂進。"}],
            [Candidate("action", "擊秦", 2, 4)],
        )
        self.assertEqual([(row.start, row.end) for row in spans], [(0, 5), (5, 9)])
        with self.assertRaisesRegex(CorpusAIError, "完整 Segment"):
            validate_model_partition(
                text,
                [{"text": "項王擊秦。"}, {"text": "軍進。"}],
                [],
            )

    def test_verified_partition_cannot_cut_an_approved_element(self):
        text = "項王擊秦。軍遂進。"
        with self.assertRaisesRegex(CorpusAIError, "切分破坏"):
            validate_model_partition(
                text,
                [{"text": "項王擊秦。"}, {"text": "軍遂進。"}],
                [Candidate("event", "擊秦。軍", 2, 6)],
            )

    def test_run_calls_model1_then_model2_before_writing(self):
        path = Path("04_segment/src/ch/seg_1.md")
        record = SegmentRecord(
            path,
            {"type": "segment", "segment_id": "seg_1"},
            "",
            "項王擊秦。軍遂進。",
            "史记",
            "項羽本紀",
            "src_han_001",
            "ch_1",
        )
        candidate = Candidate("action", "擊秦", 2, 4)
        reviewed = {path: [(candidate, "el_1", Path("06_element/el_1.md"), {}, "")]}
        model1 = ModelResponse(
            {"segments": [{"text": "項王擊秦。"}, {"text": "軍遂進。"}]},
            10,
            5,
        )
        model2 = ModelResponse(
            {
                "decision": "accept",
                "final_segments": [
                    {"text": "項王擊秦。", "reason": "完整动作"},
                    {"text": "軍遂進。", "reason": "后续叙事"},
                ],
            },
            12,
            6,
        )
        ready = {
            "models": [
                {"slot": "model1", "model": "m1", "key_configured": True},
                {"slot": "model2", "model": "m2", "key_configured": True},
            ]
        }
        with (
            patch.object(corpus_ai_workflow, "load_segment_records", return_value=[record]),
            patch.object(corpus_ai_workflow, "load_reviewed_elements", return_value=reviewed),
            patch.object(corpus_ai_workflow, "load_corpus_records", return_value=[]),
            patch.object(corpus_ai_workflow, "corpus_split_status", return_value={"current": False}),
            patch.object(corpus_ai_workflow, "model_configuration", return_value=ready),
            patch.object(corpus_ai_workflow, "cached_model_call", side_effect=[model1, model2]) as call,
            patch.object(corpus_ai_workflow, "generate_corpus_from_elements", return_value={"corpus_segment": 2, "approved_elements": 1, "merged_boundaries": 0, "removed_stale": 0}) as write,
            patch.object(corpus_ai_workflow, "_write_model_run"),
            patch.object(corpus_ai_workflow, "atomic_write_json"),
        ):
            result = run_ai_corpus_split("史记", "项羽本纪")
        self.assertEqual(call.call_count, 2)
        self.assertEqual(result["corpus_segment"], 2)
        spans_by_segment = write.call_args.kwargs["spans_by_segment"]
        self.assertEqual([row.text for row in spans_by_segment["seg_1"]], ["項王擊秦。", "軍遂進。"])


if __name__ == "__main__":
    unittest.main()
