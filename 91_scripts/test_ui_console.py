import tempfile
import time
import unittest
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.control_store import ControlStore
from app.main import create_app
from app import services


class ControlStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.store = ControlStore(Path(self.temp_dir.name) / "control.db")

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_preview_is_single_use_and_duplicate_creation_is_safe(self):
        first = self.store.create_preview("test", {"x": 1}, {"notes": 2}, "hash")
        second = self.store.create_preview("test", {"x": 1}, {"notes": 2}, "hash")
        self.assertNotEqual(first["preview_token"], second["preview_token"])
        self.assertEqual(
            self.store.require_preview(first["preview_token"], "test", {"x": 1}, "hash"),
            {"notes": 2},
        )
        self.store.consume_preview(first["preview_token"])
        with self.assertRaises(ValueError):
            self.store.require_preview(first["preview_token"], "test", {"x": 1}, "hash")

    def test_job_and_events_round_trip(self):
        job_id = self.store.create_job("test", {"x": 1})
        self.store.update_job(job_id, "completed", {"ok": True})
        job = self.store.get_job(job_id)
        self.assertEqual(job["state"], "completed")
        self.assertEqual(job["result"], {"ok": True})
        self.assertEqual(len(self.store.events_after(job_id)), 1)

    def test_interrupted_job_is_failed_on_restart(self):
        job_id = self.store.create_job("test", {"x": 1})
        restarted = ControlStore(self.store.path)
        job = restarted.get_job(job_id)
        self.assertEqual(job["state"], "failed")
        self.assertIn("重新预演", job["error"])


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        store = ControlStore(Path(self.temp_dir.name) / "control.db")
        self.store_patch = patch("app.main.ControlStore", return_value=store)
        self.store_patch.start()
        self.fingerprint_patch = patch("app.main.vault_fingerprint", return_value="stable")
        self.fingerprint_patch.start()
        self.app = create_app("secret")
        self.client = TestClient(self.app)
        self.headers = {"X-Session-Token": "secret"}

    def tearDown(self):
        self.app.state.runner.executor.shutdown(wait=True)
        self.fingerprint_patch.stop()
        self.store_patch.stop()
        self.temp_dir.cleanup()

    def test_auth_and_health(self):
        self.assertEqual(self.client.get("/api/health").status_code, 401)
        response = self.client.get("/api/health", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "ok")

    def test_remote_network_expiry_rate_limit_and_audit(self):
        audit_path = Path(self.temp_dir.name) / "remote-audit.jsonl"
        remote_app = create_app(
            "remote-secret",
            session_expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            allowed_client_networks=["127.0.0.0/8", "100.64.0.0/10"],
            audit_path=audit_path,
        )
        allowed = TestClient(remote_app, client=("100.64.1.2", 50000))
        denied = TestClient(remote_app, client=("192.168.1.20", 50000))
        try:
            response = allowed.get(
                "/api/health", headers={"X-Session-Token": "remote-secret"}
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(denied.get("/api/health", headers=self.headers).status_code, 403)
            audit = audit_path.read_text(encoding="utf-8")
            self.assertIn('"client_ip": "100.64.1.2"', audit)
            self.assertNotIn("remote-secret", audit)
        finally:
            remote_app.state.runner.executor.shutdown(wait=True)

        expired_app = create_app(
            "expired-secret",
            session_expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
        )
        expired_client = TestClient(expired_app)
        try:
            response = expired_client.get(
                "/api/health", headers={"X-Session-Token": "expired-secret"}
            )
            self.assertEqual(response.status_code, 401)
            self.assertIn("expired", response.json()["detail"].lower())
        finally:
            expired_app.state.runner.executor.shutdown(wait=True)

        limited_app = create_app("limited-secret")
        limited_client = TestClient(limited_app)
        try:
            for _ in range(5):
                self.assertEqual(
                    limited_client.get(
                        "/api/health", headers={"X-Session-Token": "wrong"}
                    ).status_code,
                    401,
                )
            self.assertEqual(
                limited_client.get(
                    "/api/health", headers={"X-Session-Token": "limited-secret"}
                ).status_code,
                429,
            )
        finally:
            limited_app.state.runner.executor.shutdown(wait=True)

    def test_preview_execute_and_job_completion(self):
        with (
            patch("app.main.preview_generation", return_value={"counts": {"chapter": 2}}),
            patch("app.main.execute_generation", return_value={"chapter": 2}),
        ):
            payload = {"source": "史记", "chapter": "项羽本纪", "limit": None}
            preview = self.client.post(
                "/api/generation/traceability/preview", headers=self.headers, json=payload
            )
            self.assertEqual(preview.status_code, 200)
            body = preview.json()
            execute = self.client.post(
                "/api/generation/traceability/execute",
                headers=self.headers,
                json={
                    **payload,
                    "preview_token": body["preview_token"],
                    "accepted": True,
                    "impact_count": body["impact_count"],
                },
            )
            self.assertEqual(execute.status_code, 200)
            job_id = execute.json()["job_id"]
            for _ in range(50):
                job = self.client.get(f"/api/jobs/{job_id}", headers=self.headers).json()
                if job["state"] == "completed":
                    break
                time.sleep(0.02)
            self.assertEqual(job["state"], "completed")
            reused = self.client.post(
                "/api/generation/traceability/execute",
                headers=self.headers,
                json={
                    **payload,
                    "preview_token": body["preview_token"],
                    "accepted": True,
                    "impact_count": body["impact_count"],
                },
            )
            self.assertIn(reused.status_code, {400, 409})

    def test_corpus_prepare_is_available_through_evidence_preview(self):
        with patch(
            "app.main.preview_evidence_action",
            return_value={"changed": 7, "changed_segments": 3},
        ):
            response = self.client.post(
                "/api/evidence/corpus-prepare/preview",
                headers=self.headers,
                json={"scope_id": "ES_TEST"},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["impact_count"], 7)


class ServiceSafetyTests(unittest.TestCase):
    def test_applied_plan_cannot_be_dispatched_again(self):
        plan = {
            "plan_id": "RP_TEST",
            "state": "applied",
            "selection": {"stage": "P1_package_delivery"},
            "batches": [
                {"index": 1, "batch_id": "RB_TEST", "state": "applied", "objects": [{}]}
            ],
        }
        with patch("app.services.read_plan", return_value=plan):
            with self.assertRaisesRegex(ValueError, "not allowed"):
                services.review_action_preview("RP_TEST", "dispatch")
            archived = services.review_action_preview("RP_TEST", "archive")
        self.assertEqual(archived["batch_count"], 1)

        plan["state"] = "planned"
        plan["batches"][0]["state"] = "planned"
        with patch("app.services.read_plan", return_value=plan):
            with self.assertRaisesRegex(ValueError, "beginning with 'ou_'"):
                services.review_action_preview("RP_TEST", "dispatch", reviewer_id="xyber")

    def test_corpus_prepare_preview_exposes_execution_lock(self):
        with patch(
            "app.services.prepare_scope_corpus",
            return_value={"protected_records": 1, "blocking_snapshots": ["ECS_TEST"]},
        ):
            result = services.preview_evidence_action(
                "corpus-prepare", {"scope_id": "ES_TEST"}
            )
        self.assertFalse(result["can_execute"])

    def test_history_normalizes_review_event_id(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            history = root / ".gigahistoria" / "review_history" / "chapter"
            history.mkdir(parents=True)
            (history / "ch_test.ndjson").write_text(
                json.dumps(
                    {
                        "review_event_id": "REV_TEST",
                        "reviewer": "ou_test",
                        "applied_at": "2026-08-02 12:00:00",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            with (
                patch("app.services.VAULT_ROOT", root),
                patch("app.services.CONTROL_ROOT", root / ".gigahistoria"),
            ):
                rows = services.list_history(10)
        self.assertEqual(rows[0]["event_id"], "REV_TEST")
        self.assertEqual(rows[0]["reviewer_id"], "ou_test")

    def test_old_evidence_policy_is_not_complete_in_console(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            scopes = root / ".gigahistoria" / "evidence_scopes"
            snapshots = root / ".gigahistoria" / "evidence_snapshots"
            scopes.mkdir(parents=True)
            snapshots.mkdir(parents=True)
            (scopes / "ES_TEST.json").write_text(
                json.dumps({"scope_id": "ES_TEST", "target": {}}), encoding="utf-8"
            )
            (snapshots / "ECS_TEST.json").write_text(
                json.dumps(
                    {"snapshot_id": "ECS_TEST", "scope_id": "ES_TEST", "complete": True}
                ),
                encoding="utf-8",
            )
            with (
                patch("app.services.VAULT_ROOT", root),
                patch("app.services.CONTROL_ROOT", root / ".gigahistoria"),
            ):
                rows = services.list_evidence_scopes()
        self.assertFalse(rows[0]["latest_complete"])
        self.assertFalse(rows[0]["latest_policy_current"])


if __name__ == "__main__":
    unittest.main()
