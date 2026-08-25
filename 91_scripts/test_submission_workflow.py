import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.control_store import ControlStore
from app.main import create_app
from app import submission_service as service
from bootstrap_workflow import bootstrap_sources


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
    "content_suitability_confirmed": True,
}


class SubmissionServiceTests(unittest.TestCase):
    def test_local_upload_infers_title_from_content_then_requires_confirmation(self):
        row = service.create_local_source_upload(
            self.store,
            "unknown.txt",
            "text/plain",
            io.BytesIO(
                ("#+TITLE: 史記\n\n項羽本紀正文內容。" * 8).encode("utf-8")
            ),
        )
        self.assertEqual(row["contributor_id"], "LOCAL_ADMIN")
        self.assertEqual(row["metadata"]["title"], "史記")
        self.assertEqual(
            row["metadata"]["title_detection_method"], "document_metadata"
        )
        self.assertFalse(row["metadata"]["copyright_confirmed"])
        self.assertEqual(row["inferred_metadata"]["title"], "史記")
        confirmed = service.confirm_submission_metadata(
            self.store,
            row["submission_id"],
            {
                **METADATA,
                "copyright_confirmed": False,
                "content_suitability_confirmed": False,
            },
        )
        self.assertTrue(confirmed["metadata"]["metadata_confirmed"])
        self.assertEqual(confirmed["metadata"]["title_detection_method"], "manual_override")
        self.assertEqual(confirmed["metadata"]["title_confidence"], 0.0)
        self.assertEqual(confirmed["metadata_confirmed_by"], "local_admin")
        preview = service.acceptance_preview(self.store, row["submission_id"])
        self.assertTrue(preview["can_execute"])

    def test_upload_session_quality_and_asset_identity_are_recorded(self):
        row = service.create_submission(
            self.store,
            self.contributor,
            "resume.txt",
            "text/plain",
            io.BytesIO(
                ("个人简历\n求职意向\n教育经历\n联系电话\n工作经历\n" * 8).encode("utf-8")
            ),
            METADATA,
            upload_session_id="US_TEST_BATCH",
        )
        self.assertEqual(row["upload_session_id"], "US_TEST_BATCH")
        self.assertTrue(row["asset_id"].startswith("SA_"))
        warnings = row["checks"]["extraction"]["quality"]["warnings"]
        self.assertTrue(any("现代履历" in warning for warning in warnings))

    def test_file_signature_mismatch_is_rejected_without_orphan(self):
        with self.assertRaisesRegex(service.SubmissionError, "文件签名不匹配"):
            service.create_submission(
                self.store,
                self.contributor,
                "fake.pdf",
                "application/pdf",
                io.BytesIO(("这不是PDF文件。" * 20).encode("utf-8")),
                METADATA,
            )
        upload_root = self.root / "00_inbox" / "uploads"
        self.assertEqual(list(upload_root.glob("*")) if upload_root.exists() else [], [])

    def test_local_upload_enriches_known_source_after_content_detection(self):
        row = service.create_local_source_upload(
            self.store,
            "史记.txt",
            "text/plain",
            io.BytesIO(("#+TITLE: 史記\n\n項羽本紀正文內容。" * 8).encode("utf-8")),
        )
        self.assertEqual(row["metadata"]["title"], "史记")
        self.assertEqual(row["metadata"]["author"], "司马迁")
        self.assertEqual(row["metadata"]["dynasty_or_period"], "西汉")
        self.assertEqual(row["metadata"]["source_classification"], "A_正史")

    def test_mandoku_modeline_does_not_override_document_title(self):
        row = service.create_local_source_upload(
            self.store,
            "史记正义.txt",
            "text/plain",
            io.BytesIO(
                (
                    "# -*- mode: mandoku-view; -*-\n"
                    "#+TITLE: 史記正義\n"
                    "#+PROPERTY: ID KR2a0004\n"
                    "史記正義正文內容。" * 8
                ).encode("utf-8")
            ),
        )
        self.assertEqual(row["metadata"]["title"], "史记正义")
        self.assertEqual(row["metadata"]["title_detection_method"], "document_metadata")
        self.assertEqual(row["metadata"]["author"], "张守节")
        inferred = service.infer_source_metadata(
            "资治通鉴.txt",
            "# -*- mode: mandoku-view -*-\n#+TITLE: 資治通鑑\n正文內容。" * 8,
        )
        self.assertEqual(inferred["title"], "资治通鉴")

    def test_six_distinct_local_uploads_are_isolated_and_parsed_independently(self):
        rows = []
        for index in range(6):
            rows.append(
                service.create_local_source_upload(
                    self.store,
                    f"史料{index + 1}.txt",
                    "text/plain",
                    io.BytesIO(
                        (f"#+TITLE: 测试史料{index + 1}\n\n这是第{index + 1}份独立史料正文。" * 8).encode("utf-8")
                    ),
                )
            )
        self.assertEqual(len({row["submission_id"] for row in rows}), 6)
        self.assertTrue(all(row["status"] == "pending_acceptance" for row in rows))
        self.assertEqual(
            [row["metadata"]["title"] for row in rows],
            [f"测试史料{index}" for index in range(1, 7)],
        )
        self.assertTrue(
            all(row["metadata"]["source_classification"] == "U_待分类" for row in rows)
        )

    def test_unexpected_scanner_failure_does_not_leave_orphan_upload(self):
        with patch.object(service, "scan_file", side_effect=RuntimeError("scanner down")):
            with self.assertRaisesRegex(RuntimeError, "scanner down"):
                self.upload()
        upload_root = self.root / "00_inbox" / "uploads"
        self.assertEqual(list(upload_root.glob("*")) if upload_root.exists() else [], [])

    def test_daily_upload_count_quota_blocks_additional_files(self):
        with patch.object(service, "MAX_DAILY_SUBMISSIONS", 1):
            self.upload()
            with self.assertRaisesRegex(service.SubmissionError, "次数已达到上限"):
                self.upload(
                    "second.txt",
                    ("第二份不同的中文史料内容。" * 10).encode("utf-8"),
                )
        quota = service.submission_quota(
            self.store,
            self.contributor["contributor_id"],
        )
        self.assertEqual(quota["daily_files"], 1)

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.store = ControlStore(self.root / ".gigahistoria" / "control.db")
        self.contributor = self.store.create_contributor("贡献者甲", service.token_hash("token"))
        self.patches = [
            patch.object(service, "VAULT_ROOT", self.root),
            patch.object(service, "CONTROL_ROOT", self.root / ".gigahistoria"),
            patch.object(service, "UPLOAD_ROOT", self.root / "00_inbox" / "uploads"),
            patch("bootstrap_workflow.VAULT_ROOT", self.root),
            patch("bootstrap_workflow.CONTROL_ROOT", self.root / ".gigahistoria"),
            patch.object(service, "scan_file", return_value={"status": "passed", "engine": "test"}),
            patch("source_catalog.CATALOG_PATH", self.root / ".gigahistoria" / "config" / "source_profiles.json"),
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

    def test_upload_accept_creates_import_candidate_without_business_objects(self):
        row = self.upload()
        self.assertEqual(row["status"], "pending_acceptance")
        self.assertTrue(row["checks"]["safe_to_accept"])
        preview = service.acceptance_preview(self.store, row["submission_id"])
        self.assertTrue(preview["can_execute"])
        result = service.accept_submission(self.store, row["submission_id"], "admin", "接收测试")
        self.assertEqual(result["status"], "accepted")
        self.assertTrue(
            (
                self.root
                / ".gigahistoria"
                / "candidates"
                / row["submission_id"]
                / "normalized.txt"
            ).is_file()
        )
        self.assertFalse((self.root / "raw" / "测试史料.txt").exists())
        self.assertFalse((self.root / "01_source" / "测试史料.md").exists())
        self.assertFalse((self.root / "00_inbox" / "submission.md").exists())
        self.assertEqual(result["candidate_status"], "new")
        self.assertEqual(result["next_step"], "史籍拆解 > 批次导入")
        self.assertFalse(
            (self.root / ".gigahistoria" / "config" / "source_profiles.json").exists()
        )

    def test_formal_import_freezes_original_normalized_and_manifest(self):
        metadata = {**METADATA, "title": "史记", "edition": "测试底本"}
        row = service.create_submission(
            self.store,
            self.contributor,
            "shiji.txt",
            "text/plain",
            io.BytesIO(("项羽本纪正式导入测试正文。" * 8).encode("utf-8")),
            metadata,
        )
        service.accept_submission(self.store, row["submission_id"], "admin", "接收")
        result = bootstrap_sources(
            False,
            "正式资产测试批次",
            "史记",
            "验证永久来源链",
            ["史记"],
            ["史记"],
            [row["submission_id"]],
        )
        imported = self.store.get_submission(row["submission_id"])
        self.assertEqual(imported["status"], "imported")
        version_root = self.root / ".gigahistoria" / "import_assets" / imported["source_version_id"]
        self.assertTrue((version_root / "original.txt").is_file())
        self.assertTrue((version_root / "normalized.txt").is_file())
        manifest = json.loads((version_root / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["candidate_id"], row["submission_id"])
        self.assertEqual(manifest["original_file_hash"], row["file_hash"])
        self.assertEqual(result["original_assets"], 1)

    def test_unimported_accepted_candidate_can_be_removed_and_reuploaded(self):
        content = ("这是可以安全移除并重新上传的史料正文。" * 8).encode("utf-8")
        row = self.upload(content=content)
        service.accept_submission(self.store, row["submission_id"], "admin", "接收")
        preview = service.removal_preview(self.store, row["submission_id"])
        self.assertTrue(preview["can_execute"])
        self.assertEqual(preview["action"], "delete_staged_candidate")
        result = service.remove_accepted_submission(
            self.store, row["submission_id"], "admin", "误接收，移除候选"
        )
        self.assertEqual(result["status"], "removed")
        self.assertFalse((self.root / "raw" / "测试史料.txt").exists())
        self.assertFalse(
            (
                self.root
                / ".gigahistoria"
                / "source_uploads"
                / f"{row['submission_id']}.json"
            ).exists()
        )
        replacement = self.upload(filename="replacement.txt", content=content)
        self.assertEqual(replacement["status"], "pending_acceptance")

    def test_new_version_supersedes_then_removal_reactivates_previous_candidate(self):
        first = self.upload(content=("这是同一史籍的第一版本正文。" * 8).encode("utf-8"))
        service.accept_submission(self.store, first["submission_id"], "admin", "接收第一版")
        second = self.upload(
            filename="second.txt",
            content=("这是同一史籍的第二版本正文。" * 8).encode("utf-8"),
        )
        preview = service.acceptance_preview(self.store, second["submission_id"])
        self.assertEqual(preview["supersedes_submission_id"], first["submission_id"])
        service.accept_submission(self.store, second["submission_id"], "admin", "接收第二版")
        self.assertEqual(self.store.get_submission(first["submission_id"])["status"], "superseded")
        service.remove_accepted_submission(
            self.store, second["submission_id"], "admin", "撤回第二版"
        )
        self.assertEqual(self.store.get_submission(first["submission_id"])["status"], "accepted")
        self.assertTrue(
            (
                self.root
                / ".gigahistoria"
                / "candidates"
                / first["submission_id"]
                / "normalized.txt"
            ).is_file()
        )

    def test_removed_candidate_upload_can_be_purged_to_content_free_tombstone(self):
        row = self.upload(content=("这是准备彻底删除的测试史料正文。" * 8).encode("utf-8"))
        upload_path = self.root / row["stored_path"]
        service.accept_submission(self.store, row["submission_id"], "admin", "接收")
        with self.assertRaisesRegex(service.SubmissionError, "先移除候选"):
            service.purge_preview(self.store, row["submission_id"])
        service.remove_accepted_submission(
            self.store, row["submission_id"], "admin", "先移除候选"
        )
        preview = service.purge_preview(self.store, row["submission_id"])
        self.assertTrue(preview["can_execute"])
        self.assertTrue(preview["upload_file_present"])
        self.assertGreater(preview["transaction_snapshots"], 0)

        result = service.purge_submission_files(
            self.store, row["submission_id"], "admin"
        )
        self.assertEqual(result["status"], "purged")
        self.assertFalse(upload_path.exists())
        tombstone = self.store.get_submission(row["submission_id"])
        self.assertEqual(tombstone["original_name"], "[purged]")
        self.assertEqual(tombstone["stored_path"], "")
        self.assertEqual(tombstone["file_hash"], "")
        self.assertEqual(tombstone["file_size"], 0)
        self.assertEqual(tombstone["metadata"], {})
        self.assertEqual(tombstone["checks"], {})
        self.assertEqual(tombstone["accepted_paths"], {})
        with self.assertRaisesRegex(service.SubmissionError, "已经彻底删除"):
            service.purge_preview(self.store, row["submission_id"])

    def test_formally_imported_candidate_cannot_be_removed(self):
        row = self.upload()
        service.accept_submission(self.store, row["submission_id"], "admin", "接收")
        staged = (
            self.root
            / ".gigahistoria"
            / "candidates"
            / row["submission_id"]
            / "normalized.txt"
        )
        run_root = self.root / ".gigahistoria" / "generation_runs" / "bootstrap"
        run_root.mkdir(parents=True)
        (run_root / "ib_test.json").write_text(
            json.dumps(
                {
                    "batch_id": "ib_test",
                    "sources": [
                        {
                            "candidate_id": row["submission_id"],
                            "title": "测试史料",
                            "source_version_id": self.store.get_submission(row["submission_id"])["source_version_id"],
                            "raw_hash": service.sha256_file(staged),
                            "source_path": "01_source/测试史料.md",
                            "snapshot_path": ".gigahistoria/import_assets/test.txt",
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        preview = service.removal_preview(self.store, row["submission_id"])
        self.assertFalse(preview["can_execute"])
        with self.assertRaisesRegex(service.SubmissionError, "正式批次"):
            service.remove_accepted_submission(
                self.store, row["submission_id"], "admin", "不应执行"
            )

    def test_duplicate_traversal_and_hash_tampering_are_blocked(self):
        row = self.upload("../../unsafe.txt")
        self.assertNotIn("..", row["stored_path"])
        with self.assertRaisesRegex(service.SubmissionError, "已提交"):
            self.upload("copy.txt")
        path = self.root / row["stored_path"]
        path.write_text("内容已经被篡改，而且长度足够用于触发哈希检查。" * 4, encoding="utf-8")
        with self.assertRaisesRegex(service.SubmissionError, "哈希已变化"):
            service.acceptance_preview(self.store, row["submission_id"])

    def test_accepting_changed_version_does_not_overwrite_formal_raw(self):
        raw = self.root / "raw" / "测试史料.txt"
        raw.parent.mkdir(parents=True)
        raw.write_text("这是此前已经存在的旧版原始史料。" * 8 + "\n", encoding="utf-8")
        row = self.upload(content=("这是贡献者提交的新版原始史料。" * 8).encode("utf-8"))
        preview = service.acceptance_preview(self.store, row["submission_id"])
        self.assertEqual(preview["candidate_status"], "new")
        service.accept_submission(self.store, row["submission_id"], "admin", "接收新版")
        self.assertIn("旧版", raw.read_text(encoding="utf-8"))
        staged = (
            self.root
            / ".gigahistoria"
            / "candidates"
            / row["submission_id"]
            / "normalized.txt"
        )
        self.assertIn("新版", staged.read_text(encoding="utf-8"))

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

    def test_admin_upload_endpoint_parses_without_predeclared_title(self):
        expected = {
            "submission_id": "SUB_LOCAL",
            "original_name": "unknown.txt",
            "status": "pending_acceptance",
        }
        with patch("app.main.create_local_source_upload", return_value=expected) as create:
            response = self.client.post(
                "/api/source-uploads",
                headers=self.admin_headers,
                files={"file": ("unknown.txt", b"document content", "text/plain")},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(create.call_args.args[1], "unknown.txt")
        self.assertEqual(response.json()["submission_id"], "SUB_LOCAL")


if __name__ == "__main__":
    unittest.main()
