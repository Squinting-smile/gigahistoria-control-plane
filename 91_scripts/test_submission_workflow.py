import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.control_store import ControlStore
from app.main import create_app
from app import submission_service as service


METADATA = {
    "title": "测试史料",
    "author": "待定",
    "dynasty_or_period": "待定",
    "edition": "测试版",
    "chapter_scope": "全书",
    "source_note": "测试提交",
    "source_classification": "D_文学演绎",
    "license_type": "unknown",
    "copyright_confirmed": True,
}


class SubmissionServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.store = ControlStore(self.root / ".gigahistoria" / "control.db")
        self.contributor = self.store.create_contributor("贡献者甲", service.token_hash("token"))
        self.patches = [
            patch.object(service, "VAULT_ROOT", self.root),
            patch.object(service, "CONTROL_ROOT", self.root / ".gigahistoria"),
            patch.object(service, "UPLOAD_ROOT", self.root / "00_inbox" / "uploads"),
            patch.object(service, "scan_file", return_value={"status": "passed", "engine": "test"}),
        ]
        for item in self.patches:
            item.start()

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.temp_dir.cleanup()

    def upload(self, filename="source.txt", content=None):
        content = content or ("这是用于测试的中文原始史料内容。" * 8).encode("utf-8")
        return service.create_submission(
            self.store,
            self.contributor,
            filename,
            "text/plain",
            io.BytesIO(content),
            METADATA,
        )

    def test_upload_accept_creates_traced_source(self):
        row = self.upload()
        self.assertEqual(row["status"], "pending_acceptance")
        self.assertTrue(row["checks"]["safe_to_accept"])
        preview = service.acceptance_preview(self.store, row["submission_id"])
        self.assertTrue(preview["can_execute"])
        result = service.accept_submission(self.store, row["submission_id"], "admin", "接收测试")
        self.assertEqual(result["status"], "accepted")
        self.assertTrue((self.root / "raw" / "测试史料.txt").is_file())
        self.assertTrue((self.root / "01_source" / "测试史料.md").is_file())
        batch = self.root / result["paths"]["ingestion_batch"]
        self.assertTrue(batch.is_file())

    def test_duplicate_traversal_and_hash_tampering_are_blocked(self):
        row = self.upload("../../unsafe.txt")
        self.assertNotIn("..", row["stored_path"])
        with self.assertRaisesRegex(service.SubmissionError, "已提交"):
            self.upload("copy.txt")
        path = self.root / row["stored_path"]
        path.write_text("内容已经被篡改，而且长度足够用于触发哈希检查。" * 4, encoding="utf-8")
        with self.assertRaisesRegex(service.SubmissionError, "哈希已变化"):
            service.acceptance_preview(self.store, row["submission_id"])

    def test_withdrawal_is_owner_scoped(self):
        row = self.upload()
        with self.assertRaisesRegex(service.SubmissionError, "不存在"):
            service.withdraw_submission(self.store, row["submission_id"], "CTR_OTHER")
        result = service.withdraw_submission(
            self.store, row["submission_id"], self.contributor["contributor_id"]
        )
        self.assertEqual(result["status"], "withdrawn")


class SubmissionApiTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.store = ControlStore(Path(self.temp_dir.name) / "control.db")
        self.store_patch = patch("app.main.ControlStore", return_value=self.store)
        self.store_patch.start()
        self.app = create_app("admin-secret")
        self.client = TestClient(self.app)
        self.admin_headers = {"X-Session-Token": "admin-secret"}

    def tearDown(self):
        self.app.state.runner.executor.shutdown(wait=True)
        self.store_patch.stop()
        self.temp_dir.cleanup()

    def test_contributor_token_cannot_use_admin_api(self):
        created = self.client.post(
            "/api/contributors", headers=self.admin_headers, json={"display_name": "贡献者乙"}
        )
        self.assertEqual(created.status_code, 200)
        token = created.json()["access_token"]
        contributor_headers = {"X-Contributor-Token": token}
        self.assertEqual(
            self.client.get("/api/contributor/me", headers=contributor_headers).status_code, 200
        )
        self.assertEqual(self.client.get("/api/submissions", headers=contributor_headers).status_code, 401)
        self.assertEqual(self.client.get("/api/contributor/me", headers=self.admin_headers).status_code, 401)

        contributor_id = created.json()["contributor_id"]
        disabled = self.client.post(
            f"/api/contributors/{contributor_id}/disable", headers=self.admin_headers
        )
        self.assertEqual(disabled.status_code, 200)
        self.assertEqual(
            self.client.get("/api/contributor/me", headers=contributor_headers).status_code, 401
        )

    def test_upload_endpoint_passes_only_authenticated_identity(self):
        contributor = self.store.create_contributor("贡献者丙", service.token_hash("upload-token"))
        expected = {
            "submission_id": "SUB_TEST",
            "contributor_id": contributor["contributor_id"],
            "status": "pending_acceptance",
        }
        with patch("app.main.create_submission", return_value=expected) as create:
            response = self.client.post(
                "/api/contributor/submissions",
                headers={"X-Contributor-Token": "upload-token"},
                data={"metadata_json": __import__("json").dumps(METADATA, ensure_ascii=False)},
                files={"file": ("source.txt", b"content", "text/plain")},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(create.call_args.args[1]["contributor_id"], contributor["contributor_id"])


if __name__ == "__main__":
    unittest.main()
