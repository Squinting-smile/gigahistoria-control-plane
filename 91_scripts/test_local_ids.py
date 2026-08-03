import json
import tempfile
import unittest
from pathlib import Path

from local_ids import LocalIdError, business_id_for, migrate_business_ids
from vault_io import read_note, write_note


class LocalIdTests(unittest.TestCase):
    def test_business_ids_are_generated_without_feishu(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            control = root / ".gigahistoria"
            source = root / "01_source" / "史记.md"
            chapter = (
                root
                / "03_chapter"
                / "src_han_001"
                / "ch_src_han_001_0007.md"
            )
            write_note(
                source,
                {
                    "type": "source",
                    "source_id": "",
                    "title": "史记",
                    "feishu_record_id": "rec_old",
                    "last_sync": "2026-07-18",
                },
                "史记",
            )
            write_note(
                chapter,
                {
                    "type": "chapter",
                    "chapter_id": "",
                    "chapter_title": "項羽本紀",
                    "source_id": "[[史记]]",
                },
                "項羽本紀",
            )
            counts = migrate_business_ids(root, control)
            source_fields, _ = read_note(source)
            chapter_fields, _ = read_note(chapter)
            self.assertEqual(source_fields["source_id"], "src_han_001")
            self.assertEqual(
                chapter_fields["chapter_id"],
                "ch_src_han_001_0007",
            )
            self.assertEqual(source_fields["feishu_record_id"], "")
            self.assertEqual(counts["ids_updated"], 2)
            registry = json.loads(
                (control / "id_registry" / "objects.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(
                registry["objects"]["chapter"]["ch_src_han_001_0007"],
                "03_chapter/src_han_001/ch_src_han_001_0007.md",
            )

    def test_source_file_id_uses_source_and_hash(self):
        fields = {
            "type": "source_file",
            "source_id": "[[史记]]",
            "file_hash": "abcdef0123456789",
        }
        self.assertEqual(
            business_id_for(Path("史记.txt"), fields),
            "fil_src_han_001_abcdef0123",
        )

    def test_duplicate_local_ids_fail_instead_of_getting_suffixes(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            for source_key in ("src_a", "src_b"):
                write_note(
                    root / "04_segment" / source_key / "same.md",
                    {
                        "type": "segment",
                        "segment_id": "",
                    },
                    source_key,
                )
            with self.assertRaises(LocalIdError):
                migrate_business_ids(root, root / ".gigahistoria")


if __name__ == "__main__":
    unittest.main()
