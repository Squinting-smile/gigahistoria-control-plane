import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.instance_runtime import InstanceAlreadyRunning, InstanceLease
from startup_workflow import (
    StartupError,
    resolve_startup_home,
    verify_and_remember_first_run,
)


class StartupWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)

    def tearDown(self):
        self.temp_dir.cleanup()

    def database(self) -> Path:
        database = self.root / "database"
        (database / ".gigahistoria").mkdir(parents=True)
        (database / "raw").mkdir()
        return database

    def test_non_frozen_start_without_home_keeps_development_default(self):
        home, first_run = resolve_startup_home("", frozen=False)
        self.assertIsNone(home)
        self.assertFalse(first_run)

    def test_frozen_first_run_uses_visual_selection(self):
        database = self.database()
        home, first_run = resolve_startup_home(
            "", frozen=True, chooser=lambda: str(database)
        )
        self.assertEqual(home, database.resolve())
        self.assertTrue(first_run)

    def test_frozen_first_run_cancel_is_not_a_database(self):
        home, first_run = resolve_startup_home("", frozen=True, chooser=lambda: "")
        self.assertIsNone(home)
        self.assertFalse(first_run)

    def test_invalid_selection_is_rejected_before_settings_import(self):
        invalid = self.root / "empty"
        invalid.mkdir()
        with self.assertRaisesRegex(StartupError, "缺少数据库目录"):
            resolve_startup_home("", frozen=True, chooser=lambda: str(invalid))

    def test_second_console_for_same_database_is_rejected(self):
        lock = self.database() / ".gigahistoria" / "console.lock"
        with InstanceLease(lock, 8765):
            with self.assertRaisesRegex(InstanceAlreadyRunning, "端口 8765"):
                with InstanceLease(lock, 8766):
                    pass

    def test_lease_is_available_after_clean_shutdown(self):
        lock = self.database() / ".gigahistoria" / "console.lock"
        with InstanceLease(lock, 8765):
            self.assertTrue(lock.with_suffix(".instance.json").is_file())
        self.assertFalse(lock.with_suffix(".instance.json").exists())
        with InstanceLease(lock, 8766):
            self.assertTrue(lock.is_file())

    def test_first_run_forces_offline_before_doctor_import(self):
        database = self.database()
        config = self.root / "instance.json"
        report = {"compatible": True, "errors": []}
        with (
            patch.dict(
                "os.environ",
                {"GIGAHISTORIA_INSTANCE_CONFIG": str(config)},
                clear=False,
            ),
            patch("doctor_workflow.inspect_database", return_value=report),
        ):
            result = verify_and_remember_first_run(database)
            self.assertEqual(result, report)
            self.assertEqual(os.environ["GIGAHISTORIA_FEISHU_MODE"], "disabled")
            saved = config.read_text(encoding="utf-8")
            self.assertIn('"feishu_mode": "disabled"', saved)


if __name__ == "__main__":
    unittest.main()
