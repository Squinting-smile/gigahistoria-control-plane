import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import doctor_workflow
from settings import ALL_TABLES


class DoctorWorkflowTests(unittest.TestCase):
    @staticmethod
    def _canonical_database(root: Path) -> None:
        directories = {
            "raw", "01_source", "03_chapter", "04_segment", ".gigahistoria",
            *(spec.directory for spec in ALL_TABLES.values()),
        }
        for name in directories:
            (root / name).mkdir(parents=True, exist_ok=True)

    def test_empty_canonical_database_is_compatible_and_not_modified(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            self._canonical_database(root)
            before = sorted(path.relative_to(root).as_posix() for path in root.rglob("*"))
            report = doctor_workflow.inspect_database(root)
            after = sorted(path.relative_to(root).as_posix() for path in root.rglob("*"))
            self.assertTrue(report["compatible"])
            self.assertTrue(report["read_only"])
            self.assertEqual(before, after)

    def test_missing_core_layout_is_incompatible_and_not_created(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            report = doctor_workflow.inspect_database(root)
            self.assertFalse(report["compatible"])
            self.assertFalse((root / "raw").exists())
            self.assertFalse((root / ".gigahistoria").exists())

    def test_wal_database_is_checked_without_touching_source_files(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            self._canonical_database(root)
            database = root / ".gigahistoria" / "control.db"
            connection = sqlite3.connect(database)
            try:
                connection.execute("PRAGMA journal_mode=WAL")
                connection.execute("PRAGMA wal_autocheckpoint=0")
                connection.execute("CREATE TABLE audit_probe (value TEXT NOT NULL)")
                connection.execute("INSERT INTO audit_probe VALUES ('current-wal-row')")
                connection.commit()
                tracked = [database, Path(f"{database}-wal"), Path(f"{database}-shm")]
                before = {
                    path.name: (path.stat().st_size, path.stat().st_mtime_ns)
                    for path in tracked
                }

                with tempfile.TemporaryDirectory() as snapshot_dir:
                    snapshot = doctor_workflow._copy_stable_sqlite_snapshot(
                        database,
                        Path(snapshot_dir),
                    )
                    snapshot_connection = sqlite3.connect(snapshot)
                    try:
                        current_rows = snapshot_connection.execute(
                            "SELECT value FROM audit_probe"
                        ).fetchall()
                    finally:
                        snapshot_connection.close()

                report = doctor_workflow.inspect_database(root)

                after = {
                    path.name: (path.stat().st_size, path.stat().st_mtime_ns)
                    for path in tracked
                }
                control_check = next(
                    row for row in report["checks"] if row["name"] == "control_db"
                )
                self.assertTrue(report["compatible"])
                self.assertEqual(control_check["status"], "ok")
                self.assertEqual(current_rows, [("current-wal-row",)])
                self.assertEqual(before, after)
            finally:
                connection.close()

    def test_ui_launcher_help_accepts_external_home_without_importing_database(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            result = subprocess.run(
                [
                    sys.executable,
                    "gigahistoria_ui.py",
                    "--home",
                    temp_dir,
                    "--help",
                ],
                cwd=Path(__file__).parent,
                env={key: value for key, value in os.environ.items() if key != "GIGAHISTORIA_HOME"},
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("--home", result.stdout)

    def test_standalone_doctor_json_uses_requested_home(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            result = subprocess.run(
                [sys.executable, "gigahistoria_doctor.py", "--home", temp_dir, "--json"],
                cwd=Path(__file__).parent,
                env={key: value for key, value in os.environ.items() if key != "GIGAHISTORIA_HOME"},
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(result.returncode, 2)
            payload = json.loads(result.stdout)
            self.assertEqual(Path(payload["home"]), Path(temp_dir).resolve())
            self.assertTrue(payload["read_only"])


if __name__ == "__main__":
    unittest.main()
