import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from app.control_store import CONTROL_SCHEMA_VERSION, ControlStore


class ControlStoreMigrationTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.path = self.root / ".gigahistoria" / "control.db"

    def tearDown(self):
        self.temp_dir.cleanup()

    def version(self) -> int:
        with closing(sqlite3.connect(self.path)) as connection:
            return connection.execute(
                "SELECT MAX(version) FROM schema_migrations"
            ).fetchone()[0]

    def test_new_database_reaches_current_version_without_backup(self):
        ControlStore(self.path)
        self.assertEqual(self.version(), CONTROL_SCHEMA_VERSION)
        self.assertFalse((self.path.parent / "backups").exists())

    def test_legacy_database_is_backed_up_before_migration(self):
        self.path.parent.mkdir(parents=True)
        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute("CREATE TABLE legacy_marker(value TEXT)")
            connection.execute("INSERT INTO legacy_marker VALUES ('preserve-me')")
            connection.commit()
        ControlStore(self.path)
        backups = list((self.path.parent / "backups" / "control_db").glob("*.db"))
        self.assertEqual(len(backups), 1)
        with closing(sqlite3.connect(backups[0])) as connection:
            value = connection.execute("SELECT value FROM legacy_marker").fetchone()[0]
        self.assertEqual(value, "preserve-me")

    def test_failed_migration_restores_legacy_database(self):
        self.path.parent.mkdir(parents=True)
        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute("CREATE TABLE legacy_marker(value TEXT)")
            connection.execute("INSERT INTO legacy_marker VALUES ('original')")
            connection.commit()
        with patch.object(ControlStore, "_apply_v2", side_effect=RuntimeError("injected")):
            with self.assertRaisesRegex(RuntimeError, "injected"):
                ControlStore(self.path)
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(
                connection.execute("SELECT value FROM legacy_marker").fetchone()[0],
                "original",
            )
            tables = {
                row[0] for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
        self.assertNotIn("schema_migrations", tables)

    def test_future_database_version_is_rejected_without_change(self):
        self.path.parent.mkdir(parents=True)
        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute(
                "CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY, name TEXT, applied_at TEXT)"
            )
            connection.execute(
                "INSERT INTO schema_migrations VALUES (?, 'future', 'now')",
                (CONTROL_SCHEMA_VERSION + 1,),
            )
            connection.commit()
        before = self.path.read_bytes()
        with self.assertRaisesRegex(RuntimeError, "高于程序支持版本"):
            ControlStore(self.path)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse((self.path.parent / "backups").exists())

    def test_current_version_with_missing_table_columns_is_rejected(self):
        self.path.parent.mkdir(parents=True)
        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute(
                "CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY, name TEXT, applied_at TEXT)"
            )
            connection.execute(
                "INSERT INTO schema_migrations VALUES (?, 'current', 'now')",
                (CONTROL_SCHEMA_VERSION,),
            )
            connection.commit()
        with self.assertRaisesRegex(sqlite3.DatabaseError, "字段合同不完整"):
            ControlStore(self.path)


if __name__ == "__main__":
    unittest.main()
