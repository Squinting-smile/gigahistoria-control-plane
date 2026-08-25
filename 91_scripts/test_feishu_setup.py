import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import feishu_setup
from settings import EXPECTED_FIELD_NAMES, EXPECTED_FIELD_TYPES
from sync_feishu import LiveField


class FakeClient:
    def __init__(self, duplicate: bool = False, missing_field: bool = False):
        self.duplicate = duplicate
        self.missing_field = missing_field

    def run(self, args):
        if "+url-resolve" in args:
            return {"data": {"base_token": "bas_test", "resource_type": "bitable", "title": "测试工作台"}}
        if "+table-list" in args:
            tables = [
                {"id": "tbl_queue", "name": "ReviewQueue审核队列", "records_count": 1},
                {"id": "tbl_batch", "name": "ReviewBatch审核批次", "records_count": 2},
                {"id": "tbl_run", "name": "ModelRun模型运行记录", "records_count": 3},
            ]
            if self.duplicate:
                tables.append({"id": "tbl_queue_2", "name": "ReviewQueue备份", "records_count": 0})
            return {"data": {"tables": tables}}
        raise AssertionError(args)

    def fields(self, spec):
        names = set(EXPECTED_FIELD_NAMES[spec.record_type])
        if self.missing_field:
            names.remove(next(iter(names)))
        return {
            name: LiveField(
                name,
                EXPECTED_FIELD_TYPES[spec.record_type][name],
                frozenset(),
                "",
                "",
            )
            for name in names
        }


class FeishuSetupTests(unittest.TestCase):
    def test_discovers_three_tables_and_validates_fields(self):
        result = feishu_setup.discover_review_base(
            "https://example.feishu.cn/wiki/abc", FakeClient()
        )
        self.assertTrue(result["can_execute"])
        self.assertEqual(
            result["mapping"],
            {
                "review_queue": "tbl_queue",
                "review_batch": "tbl_batch",
                "model_run": "tbl_run",
            },
        )

    def test_ambiguous_table_name_blocks_configuration(self):
        result = feishu_setup.discover_review_base(
            "https://example.feishu.cn/base/abc", FakeClient(duplicate=True)
        )
        self.assertFalse(result["can_execute"])
        self.assertTrue(any("多张表" in error for error in result["errors"]))

    def test_field_mismatch_blocks_configuration(self):
        result = feishu_setup.discover_review_base(
            "https://example.feishu.cn/base/abc", FakeClient(missing_field=True)
        )
        self.assertFalse(result["can_execute"])
        self.assertTrue(any(row["missing"] for row in result["tables"]))

    def test_non_feishu_style_url_is_rejected_before_cli(self):
        with self.assertRaisesRegex(ValueError, "完整的飞书"):
            feishu_setup.discover_review_base("https://example.com/not-base", FakeClient())

    def test_configuration_writes_only_local_mapping_and_next_start(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            mapping = Path(temp_dir) / "feishu_tables.json"
            result = feishu_setup.discover_review_base(
                "https://example.feishu.cn/base/abc", FakeClient()
            )
            with (
                patch.object(feishu_setup, "MAPPING_PATH", mapping),
                patch.object(feishu_setup, "discover_review_base", return_value=result),
                patch.object(feishu_setup, "save_instance_config") as save_instance,
            ):
                configured = feishu_setup.configure_review_base(
                    "https://example.feishu.cn/base/abc"
                )
            self.assertTrue(configured["configured"])
            self.assertIn("review_base_token", mapping.read_text(encoding="utf-8"))
            save_instance.assert_called_once()

    def test_instance_save_failure_restores_previous_mapping(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            mapping = Path(temp_dir) / "feishu_tables.json"
            mapping.write_text('{"previous": true}\n', encoding="utf-8")
            result = feishu_setup.discover_review_base(
                "https://example.feishu.cn/base/abc", FakeClient()
            )
            with (
                patch.object(feishu_setup, "MAPPING_PATH", mapping),
                patch.object(feishu_setup, "discover_review_base", return_value=result),
                patch.object(feishu_setup, "save_instance_config", side_effect=RuntimeError("injected")),
                self.assertRaisesRegex(RuntimeError, "injected"),
            ):
                feishu_setup.configure_review_base("https://example.feishu.cn/base/abc")
            self.assertEqual(mapping.read_text(encoding="utf-8"), '{"previous": true}\n')


if __name__ == "__main__":
    unittest.main()
