import tempfile
import unittest
import json
from pathlib import Path
from unittest.mock import Mock, patch

from vault_io import (
    generated_write_note,
    link_target,
    parse_frontmatter,
    read_note,
    replace_with_retry,
    restore_snapshot,
    workflow_lock,
    write_note,
)


class VaultIoTests(unittest.TestCase):
    def test_yaml_null_like_text_round_trips_as_text(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "assessment.md"
            write_note(path, {"controversy_status": "none"}, "")
            fields, _ = read_note(path)
            self.assertEqual(fields["controversy_status"], "none")

    def test_user_field_json_array_round_trips(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "review.md"
            write_note(
                path,
                {
                    "type": "review_queue",
                    "assignee": [{"id": "ou_xyber"}],
                },
                "审核",
            )
            fields, body = read_note(path)
            self.assertEqual(fields["assignee"], [{"id": "ou_xyber"}])
            self.assertEqual(body, "审核")

    def test_frontmatter_parser_handles_blocks_lists_numbers_and_bom(self):
        fields, body = parse_frontmatter(
            "\ufeff---\ntype: segment\nsequence_number: 2\nlinks: [\"[[a]]\", \"[[b]]\"]\n"
            "original_text: |\n  項籍者，\n  下相人也。\n---\n\n# Segment\n"
        )
        self.assertEqual(fields["sequence_number"], 2)
        self.assertEqual(fields["links"], ["[[a]]", "[[b]]"])
        self.assertEqual(fields["original_text"], "項籍者，\n下相人也。")
        self.assertIn("# Segment", body)

    def test_link_target_accepts_obsidian_links(self):
        self.assertEqual(link_target("[[seg_001|显示名]]"), "seg_001")
        self.assertEqual(link_target("seg_002"), "seg_002")

    def test_atomic_replace_retries_transient_windows_file_locks(self):
        temp = Mock()
        temp.replace.side_effect = [PermissionError("locked"), None]
        with patch("vault_io.time.sleep") as sleep:
            replace_with_retry(temp, Path("target.md"), attempts=2)
        self.assertEqual(temp.replace.call_count, 2)
        sleep.assert_called_once()

    def test_incremental_generation_preserves_review_lifecycle_metadata(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "element.md"
            fields = {
                "type": "element",
                "element_id": "el_1",
                "element_value": "项羽",
                "review_status": "approved",
                "stage_review_statuses": '{"B5_element_bind":"approved"}',
                "reviewer": "ou_reviewer",
                "reviewed_at": "2026-07-23 21:00:00",
            }
            write_note(path, fields, "元素")
            result = generated_write_note(
                path,
                {
                    "type": "element",
                    "element_id": "el_1",
                    "element_value": "项羽",
                    "review_status": "draft_ai",
                },
                "元素",
            )
            updated, _ = read_note(path)
            self.assertEqual(result, "unchanged")
            self.assertEqual(updated["reviewer"], "ou_reviewer")
            self.assertIn("B5_element_bind", updated["stage_review_statuses"])

    def test_snapshot_restore_rejects_path_traversal(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir) / "vault"
            root.mkdir()
            snapshot = root / "snapshot.json"
            snapshot.write_text(
                json.dumps(
                    {
                        "schema": "gigahistoria.file_snapshot",
                        "files": [
                            {
                                "path": "../outside.txt",
                                "exists": True,
                                "content": "must not be written",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises(RuntimeError):
                restore_snapshot(root, snapshot)
            self.assertFalse((root.parent / "outside.txt").exists())

    def test_workflow_lock_only_removes_its_own_token(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            lock_path = Path(temp_dir) / "workflow.lock"
            with workflow_lock(lock_path):
                replacement = {
                    "pid": 999999,
                    "owner_token": "replacement-owner",
                    "created_at": 0,
                }
                lock_path.write_text(json.dumps(replacement), encoding="utf-8")
            self.assertTrue(lock_path.exists())
            self.assertEqual(
                json.loads(lock_path.read_text(encoding="utf-8"))["owner_token"],
                "replacement-owner",
            )


if __name__ == "__main__":
    unittest.main()
