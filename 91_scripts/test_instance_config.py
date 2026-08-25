import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import instance_config
from sync_feishu import LarkClient, LarkError


class InstanceConfigTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.config_path = self.root / "machine" / "instance.json"
        self.env_patch = patch.dict(
            "os.environ",
            {"GIGAHISTORIA_INSTANCE_CONFIG": str(self.config_path)},
        )
        self.env_patch.start()

    def tearDown(self):
        self.env_patch.stop()
        self.temp_dir.cleanup()

    def database(self) -> Path:
        database = self.root / "database"
        (database / ".gigahistoria").mkdir(parents=True)
        (database / "raw").mkdir()
        return database

    def feishu_config(self) -> Path:
        path = self.root / "feishu_tables.json"
        path.write_text(
            json.dumps(
                {
                    "review_base_token": "base_review_test",
                    "review_tables": {
                        "review_queue": "tbl_queue",
                        "review_batch": "tbl_batch",
                        "model_run": "tbl_run",
                    },
                }
            ),
            encoding="utf-8",
        )
        return path

    def test_database_home_requires_database_structure(self):
        empty = self.root / "empty"
        empty.mkdir()
        invalid = instance_config.inspect_database_home(str(empty))
        self.assertFalse(invalid["valid"])
        self.assertIn(".gigahistoria", invalid["errors"][0])
        valid = instance_config.inspect_database_home(str(self.database()))
        self.assertTrue(valid["valid"])
        self.assertGreater(valid["free_bytes"], 0)

    def test_feishu_mapping_requires_review_base_and_three_tables(self):
        missing_path = self.root / "missing.json"
        invalid = instance_config.inspect_feishu_config(str(missing_path), "lark_cli")
        self.assertFalse(invalid["valid"])
        valid = instance_config.inspect_feishu_config(
            str(self.feishu_config()), "lark_cli"
        )
        self.assertTrue(valid["valid"])
        self.assertEqual(len(valid["configured_tables"]), 3)
        offline = instance_config.inspect_feishu_config("", "disabled")
        self.assertTrue(offline["valid"])

    def test_saved_profile_contains_paths_and_mode_but_no_credentials(self):
        result = instance_config.save_instance_config(
            str(self.database()),
            "lark_cli",
            str(self.feishu_config()),
        )
        self.assertTrue(result["saved"])
        saved = instance_config.read_instance_config()
        self.assertEqual(saved["feishu_mode"], "lark_cli")
        serialized = self.config_path.read_text(encoding="utf-8")
        self.assertNotIn("app_secret", serialized)
        self.assertNotIn("access_token", serialized)

    def test_database_location_update_preserves_feishu_configuration(self):
        first_database = self.database()
        feishu_path = self.feishu_config()
        instance_config.save_instance_config(
            str(first_database), "lark_cli", str(feishu_path)
        )
        second_database = self.root / "database-two"
        (second_database / ".gigahistoria").mkdir(parents=True)
        (second_database / "raw").mkdir()

        result = instance_config.save_database_config(str(second_database))

        self.assertTrue(result["restart_required"])
        saved = instance_config.read_instance_config()
        self.assertEqual(saved["database_home"], str(second_database.resolve()))
        self.assertEqual(saved["feishu_mode"], "lark_cli")
        self.assertEqual(saved["feishu_config_path"], str(feishu_path.resolve()))

    def test_offline_mode_blocks_lark_client(self):
        with patch("sync_feishu.FEISHU_MODE", "disabled"):
            with self.assertRaisesRegex(LarkError, "离线试用模式"):
                LarkClient()

    def test_offline_setup_client_rejects_write_commands(self):
        with patch("sync_feishu.FEISHU_MODE", "disabled"), patch(
            "sync_feishu.shutil.which", return_value="lark-cli"
        ):
            client = LarkClient(allow_disabled_readonly=True)
            with self.assertRaisesRegex(LarkError, "只允许读取"):
                client.run(["base", "+record-delete"])


if __name__ == "__main__":
    unittest.main()
