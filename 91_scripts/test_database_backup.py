import tempfile
import unittest
import json
from pathlib import Path

from app.control_store import ControlStore
from database_backup import create_backup, preview_backup, preview_restore, restore_to_copy, verify_backup


class DatabaseBackupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.vault = root / "Vault"
        for name in ("raw", "01_source", "03_chapter", "04_segment", ".gigahistoria"):
            (self.vault / name).mkdir(parents=True, exist_ok=True)
        (self.vault / "raw" / "source.txt").write_text("原始语料", encoding="utf-8")
        ControlStore(self.vault / ".gigahistoria" / "control.db")
        self.backups = root / "Backups"

    def tearDown(self):
        self.temp.cleanup()

    def test_backup_verifies_and_restores_only_to_new_copy(self):
        preview = preview_backup(str(self.backups), self.vault)
        self.assertTrue(preview["can_execute"])
        self.assertFalse(self.backups.exists())
        result = create_backup(str(self.backups), self.vault)
        self.assertTrue(verify_backup(result["backup_path"])["valid"])
        restored = Path(self.temp.name) / "Restored"
        restore_preview = preview_restore(result["backup_path"], str(restored))
        self.assertTrue(restore_preview["can_execute"])
        output = restore_to_copy(result["backup_path"], str(restored))
        self.assertEqual(output["restored_path"], str(restored))
        self.assertEqual((restored / "raw" / "source.txt").read_text(encoding="utf-8"), "原始语料")
        with self.assertRaisesRegex(ValueError, "尚不存在"):
            preview_restore(result["backup_path"], str(restored))

    def test_tampered_backup_is_rejected(self):
        result = create_backup(str(self.backups), self.vault)
        backup = Path(result["backup_path"])
        (backup / "raw" / "source.txt").write_text("已篡改", encoding="utf-8")
        self.assertFalse(verify_backup(str(backup))["valid"])
        with self.assertRaisesRegex(ValueError, "完整性"):
            preview_restore(str(backup), str(Path(self.temp.name) / "Copy"))

    def test_backup_destination_cannot_be_inside_or_above_database(self):
        with self.assertRaisesRegex(ValueError, "之外"):
            preview_backup(str(self.vault / "backups"), self.vault)
        with self.assertRaisesRegex(ValueError, "之外"):
            preview_backup(str(self.vault.parent), self.vault)

    def test_restore_rejects_nested_destination_and_manifest_traversal(self):
        result = create_backup(str(self.backups), self.vault)
        backup = Path(result["backup_path"])
        with self.assertRaisesRegex(ValueError, "备份目录之外"):
            preview_restore(str(backup), str(backup / "nested-copy"))
        manifest_path = backup / "gigahistoria-backup.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["directories"].append("../../escape")
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "不安全路径"):
            restore_to_copy(str(backup), str(Path(self.temp.name) / "SafeCopy"))


if __name__ == "__main__":
    unittest.main()
