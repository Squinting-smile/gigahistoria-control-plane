import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import reviewer_directory


class ReviewerDirectoryTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.path = Path(self.temp_dir.name) / "reviewers.json"
        self.path_patch = patch.object(reviewer_directory, "DIRECTORY_PATH", self.path)
        self.path_patch.start()

    def tearDown(self):
        self.path_patch.stop()
        self.temp_dir.cleanup()

    def test_directory_starts_empty_and_is_per_database(self):
        self.assertEqual(reviewer_directory.list_reviewers(), [])
        reviewer_directory.save_reviewer("审核甲", "ou_alpha")
        self.assertEqual(
            reviewer_directory.list_reviewers()[0]["open_id"], "ou_alpha"
        )

    def test_disabled_reviewer_is_not_available_for_dispatch(self):
        reviewer_directory.save_reviewer("审核甲", "ou_alpha")
        self.assertTrue(reviewer_directory.disable_reviewer("ou_alpha"))
        self.assertEqual(reviewer_directory.list_reviewers(), [])
        self.assertEqual(len(reviewer_directory.list_reviewers(True)), 1)

    def test_search_excludes_external_and_inactive_users(self):
        client = MagicMock()
        client.run.return_value = {
            "data": {
                "users": [
                    {"open_id": "ou_active", "localized_name": "甲", "is_activated": True},
                    {"open_id": "ou_inactive", "localized_name": "乙", "is_activated": False},
                ]
            }
        }
        with patch("reviewer_directory.create_review_client", return_value=client):
            rows = reviewer_directory.search_feishu_reviewers("甲")
        self.assertEqual(rows, [{"name": "甲", "open_id": "ou_active"}])
        command = client.run.call_args.args[0]
        self.assertIn("--exclude-external-users", command)

    def test_resolve_rejects_missing_or_inactive_user(self):
        client = MagicMock()
        client.run.return_value = {"data": {"users": []}}
        with (
            patch("reviewer_directory.create_review_client", return_value=client),
            self.assertRaisesRegex(ValueError, "不存在"),
        ):
            reviewer_directory.resolve_feishu_reviewer("ou_missing")


if __name__ == "__main__":
    unittest.main()
