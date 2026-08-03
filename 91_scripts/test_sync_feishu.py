import tempfile
import unittest
import subprocess
from pathlib import Path
from unittest.mock import Mock, patch

import sync_feishu
from settings import (
    EXPECTED_FIELD_COUNTS,
    EXPECTED_FIELD_NAMES,
    EXPECTED_SELECT_OPTIONS,
    MANDATORY_MANUAL_FIELDS,
    normalize_select_value,
)
from sync_feishu import (
    LarkClient,
    LarkError,
    LiveField,
    convert_value,
    extract_record_id,
    response_records,
    unwrap_cell,
    source_context,
)
from vault_io import write_note


class StubIndex:
    def resolve(self, table_id, value):
        return "rec_123" if value else ""


class SyncTests(unittest.TestCase):
    def _client_without_discovery(self):
        client = object.__new__(LarkClient)
        client.executable = "lark-cli"
        client.env = {}
        return client

    def test_contract_has_260_live_fields(self):
        self.assertEqual(sum(EXPECTED_FIELD_COUNTS.values()), 260)

    def test_review_queue_contract_delegates_assignment_control_to_platform(self):
        self.assertEqual(EXPECTED_FIELD_COUNTS["review_queue"], 38)
        self.assertTrue(
            {"locked_by", "locked_at", "lock_expires_at"}.isdisjoint(
                EXPECTED_FIELD_NAMES["review_queue"]
            )
        )
        self.assertIn("assignee", EXPECTED_FIELD_NAMES["review_queue"])
        self.assertIn("assignment_status", EXPECTED_FIELD_NAMES["review_queue"])

    def test_only_four_fields_are_mandatory_human_decisions(self):
        self.assertEqual(sum(len(fields) for fields in MANDATORY_MANUAL_FIELDS.values()), 4)
        self.assertEqual(
            MANDATORY_MANUAL_FIELDS["review_queue"],
            {"review_comments", "human_decision"},
        )
        self.assertEqual(
            MANDATORY_MANUAL_FIELDS["confidence_assessment"],
            {"adjustment_reason"},
        )
        self.assertEqual(
            MANDATORY_MANUAL_FIELDS["package_manifest"],
            {"client_delivery_status"},
        )

    def test_package_delivery_values_are_part_of_both_review_table_contracts(self):
        for record_type in ("review_queue", "review_batch"):
            self.assertIn(
                "P1_package_delivery",
                EXPECTED_SELECT_OPTIONS[(record_type, "pipeline_stage")],
            )
            self.assertIn(
                "package_manifest",
                EXPECTED_SELECT_OPTIONS[(record_type, "object_type")],
            )

    def test_legacy_source_values_normalize_to_live_options(self):
        self.assertEqual(normalize_select_value("source_classification", "A"), "A_正史")
        self.assertEqual(normalize_select_value("language", "文言文"), "zh-Hant")

    def test_link_cell_uses_record_id_objects(self):
        field = LiveField("source_id", "link", frozenset(), "tbl_source", "人工")
        self.assertEqual(convert_value(field, "[[史记]]", StubIndex()), [{"id": "rec_123"}])

    def test_current_cli_matrix_response_is_normalized(self):
        result = {
            "data": {
                "fields": ["chapter_id", "review_status"],
                "data": [["chp_001", ["draft_ai"]]],
                "record_id_list": ["rec_001"],
                "has_more": False,
            }
        }
        self.assertEqual(
            response_records(result),
            [
                {
                    "record_id": "rec_001",
                    "fields": {
                        "chapter_id": "chp_001",
                        "review_status": ["draft_ai"],
                    },
                }
            ],
        )
        self.assertEqual(extract_record_id(result), "rec_001")
        self.assertEqual(unwrap_cell(["draft_ai"]), "draft_ai")

    def test_source_context_follows_nested_paths_and_element_links(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            chapter = root / "03_chapter" / "src_han_001" / "ch_src_han_001_0007.md"
            element = (
                root / "06_element" / "src_han_001" / "ch_src_han_001_0007"
                / "part_0001" / "el_1.md"
            )
            entity = root / "07_entity" / "person" / "00" / "ent_1.md"
            write_note(
                chapter,
                {
                    "type": "chapter",
                    "chapter_id": "ch_src_han_001_0007",
                    "chapter_title": "項羽本紀",
                    "chapter_number": 7,
                },
                "章节",
            )
            write_note(
                element,
                {"type": "element", "element_id": "el_1"},
                "元素",
            )
            write_note(
                entity,
                {"type": "entity", "entity_id": "ent_1", "element_ids": ["[[el_1]]"]},
                "实体",
            )
            fields = {"type": "entity", "element_ids": ["[[el_1]]"]}
            with patch.object(sync_feishu, "VAULT_ROOT", root):
                result = source_context(entity, fields)
            self.assertEqual(result[:4], (
                "src_han_001", "史记", "ch_src_han_001_0007", "項羽本紀",
            ))


    def test_read_command_retries_transient_timeout(self):
        success = Mock(returncode=0, stdout='{"ok": true}', stderr="")
        with (
            patch.object(
                sync_feishu.subprocess,
                "run",
                side_effect=[subprocess.TimeoutExpired("lark-cli", 300), success],
            ) as run,
            patch.object(sync_feishu.time, "sleep"),
        ):
            result = self._client_without_discovery().run(["base", "+record-list"])
        self.assertTrue(result["ok"])
        self.assertEqual(run.call_count, 2)

    def test_write_command_does_not_retry_timeout(self):
        with patch.object(
            sync_feishu.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired("lark-cli", 300),
        ) as run:
            with self.assertRaises(LarkError):
                self._client_without_discovery().run(["base", "+record-create"])
        self.assertEqual(run.call_count, 1)


if __name__ == "__main__":
    unittest.main()
