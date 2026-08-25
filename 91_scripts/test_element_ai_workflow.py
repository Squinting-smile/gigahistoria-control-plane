import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import element_ai_workflow as workflow
from generate_semantic_assets import Candidate


class ElementAIWorkflowTests(unittest.TestCase):
    def setUp(self):
        workflow._SESSION_KEYS.clear()

    def test_model_configuration_never_persists_or_returns_api_key(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "models.json"
            rows = [
                {
                    "slot": slot,
                    "provider": "openai",
                    "base_url": "https://api.example.com/v1",
                    "model": f"test-{slot}",
                    "api_key_env": "",
                    "api_key": f"secret-{slot}",
                    "timeout_seconds": 90,
                }
                for slot in ("model1", "model2")
            ]
            with patch.object(workflow, "CONFIG_PATH", config_path):
                public = workflow.save_model_configuration(rows)
                stored = config_path.read_text(encoding="utf-8")
            self.assertNotIn("secret-model1", stored)
            self.assertNotIn("secret-model2", stored)
            self.assertTrue(all(row["key_configured"] for row in public["models"]))
            self.assertTrue(all("api_key" not in row for row in public["models"]))

    def test_candidate_must_resolve_to_exact_requested_occurrence(self):
        text = "項羽擊秦軍，項羽乃還。"
        candidate = workflow._normalize_candidate(
            text,
            {
                "element_type": "person",
                "quoted_text": "項羽",
                "occurrence_index": 2,
            },
        )
        self.assertEqual(candidate["start_offset"], 6)
        self.assertEqual(candidate["end_offset"], 8)
        self.assertIsNone(
            workflow._normalize_candidate(
                text,
                {
                    "element_type": "person",
                    "quoted_text": "不存在",
                    "occurrence_index": 1,
                },
            )
        )

    def test_model2_accept_revise_reject_and_missing_are_merged(self):
        text = "項籍者，下相人也。"
        first = [
            workflow._normalize_candidate(text, {"element_type": "person", "quoted_text": "項籍", "occurrence_index": 1}),
            workflow._normalize_candidate(text, {"element_type": "person", "quoted_text": "下相人", "occurrence_index": 1}),
        ]
        result, stats = workflow._merge_verified(
            text,
            first,
            {
                "verdicts": [
                    {"candidate_key": first[0]["candidate_key"], "decision": "accept"},
                    {"candidate_key": first[1]["candidate_key"], "decision": "reject"},
                ],
                "missing_elements": [
                    {"element_type": "location", "quoted_text": "下相", "occurrence_index": 1}
                ],
            },
        )
        self.assertEqual(
            result,
            [Candidate("person", "項籍", 0, 2), Candidate("location", "下相", 4, 6)],
        )
        self.assertEqual(stats["accepted"], 1)
        self.assertEqual(stats["rejected"], 1)
        self.assertEqual(stats["missing_added"], 1)

    def test_cached_calls_do_not_repeat_api_request(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            cache_root = Path(temp_dir)
            response = workflow.ModelResponse({"elements": []}, 12, 3)
            config = {
                "provider": "openai",
                "base_url": "https://api.example.com/v1",
                "model": "test-model",
                "api_key_env": "",
                "timeout_seconds": 90,
            }
            with (
                patch.object(workflow, "CACHE_ROOT", cache_root),
                patch.object(workflow, "_load_config", return_value={"model1": config, "model2": config}) as config_loader,
                patch.object(workflow, "_call_model", return_value=response) as call,
            ):
                first = workflow._cached_model_call("model1", {"text": "项羽"}, [])
                second = workflow._cached_model_call("model1", {"text": "项羽"}, [])
            self.assertFalse(first.cached)
            self.assertTrue(second.cached)
            self.assertEqual(call.call_count, 1)
            self.assertEqual(call.call_args.args[2], "corpus")
            self.assertTrue(all(item.args == ("corpus",) for item in config_loader.call_args_list))
            self.assertEqual(second.input_tokens, 0)

    def test_element_preview_reuses_decomposition_model_binding(self):
        ready = {
            "models": [
                {"slot": "model1", "model": "m1", "key_configured": True},
                {"slot": "model2", "model": "m2", "key_configured": True},
            ]
        }
        with (
            patch.object(workflow, "load_segment_records", return_value=[object()]),
            patch.object(workflow, "model_configuration", return_value=ready) as configuration,
        ):
            result = workflow.preview_ai_extraction("史记", "项羽本纪")

        configuration.assert_called_once_with("corpus")
        self.assertTrue(result["models_ready"])


if __name__ == "__main__":
    unittest.main()
