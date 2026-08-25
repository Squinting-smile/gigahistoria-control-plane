import json
import sqlite3
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import services
from app import job_runner as job_runner_module
from app.control_store import ControlStore
from app.job_runner import JobRunner
from app.main import create_app
from bootstrap_workflow import (
    bootstrap_sources,
    cancel_ingestion_batch,
    list_import_candidates,
    list_ingestion_batches,
)
from source_catalog import save_source_entry
from vault_io import read_note, sha256_file, write_note


class ControlStoreTests(unittest.TestCase):
    def test_remote_side_effect_job_does_not_erase_local_resume_evidence(self):
        vault = Path(self.temp_dir.name) / "remote-vault"
        control = vault / ".gigahistoria"
        log_path = vault / "13_review" / "transfer.md"
        log_path.parent.mkdir(parents=True)
        log_path.write_text("before", encoding="utf-8")

        def partial_dispatch():
            log_path.write_text("remote chunk 1 completed", encoding="utf-8")
            raise RuntimeError("remote chunk 2 failed")

        with (
            patch.object(job_runner_module, "VAULT_ROOT", vault),
            patch.object(job_runner_module, "CONTROL_ROOT", control),
        ):
            runner = JobRunner(self.store)
            runner.audit_snapshots = False
            runner.transactional = True
            try:
                job_id = runner.submit("review.dispatch", {}, partial_dispatch)
                deadline = time.time() + 3
                while time.time() < deadline:
                    job = self.store.get_job(job_id)
                    if job and job["state"] in {"completed", "failed"}:
                        break
                    time.sleep(0.02)
            finally:
                runner.executor.shutdown(wait=True)
        self.assertEqual(job["state"], "failed")
        self.assertEqual(log_path.read_text(encoding="utf-8"), "remote chunk 1 completed")

    def test_failed_job_restores_existing_files_and_removes_new_outputs(self):
        vault = Path(self.temp_dir.name) / "vault"
        control = vault / ".gigahistoria"
        existing = vault / "04_segment" / "existing.md"
        created = vault / "04_segment" / "created.md"
        existing.parent.mkdir(parents=True)
        existing.write_text("before", encoding="utf-8")

        def failing_job():
            existing.write_text("after", encoding="utf-8")
            created.write_text("partial", encoding="utf-8")
            raise RuntimeError("stop")

        with (
            patch.object(job_runner_module, "VAULT_ROOT", vault),
            patch.object(job_runner_module, "CONTROL_ROOT", control),
        ):
            runner = JobRunner(self.store)
            runner.audit_snapshots = False
            runner.transactional = True
            try:
                job_id = runner.submit("generation.test-rollback", {}, failing_job)
                deadline = time.time() + 3
                while time.time() < deadline:
                    job = self.store.get_job(job_id)
                    if job and job["state"] in {"completed", "failed"}:
                        break
                    time.sleep(0.02)
            finally:
                runner.executor.shutdown(wait=True)
        self.assertEqual(job["state"], "failed")
        self.assertEqual(existing.read_text(encoding="utf-8"), "before")
        self.assertFalse(created.exists())

    def test_job_rechecks_confirmed_input_hash_after_acquiring_execution_slot(self):
        runner = JobRunner(self.store)
        runner.audit_snapshots = False
        called: list[bool] = []
        try:
            job_id = runner.submit(
                "test.stale",
                {},
                lambda: called.append(True) or {"ok": True},
                expected_input_hash="confirmed",
                input_hash_provider=lambda: "changed",
            )
            deadline = time.time() + 3
            while time.time() < deadline:
                job = self.store.get_job(job_id)
                if job and job["state"] in {"completed", "failed"}:
                    break
                time.sleep(0.02)
        finally:
            runner.executor.shutdown(wait=True)
        self.assertEqual(job["state"], "failed")
        self.assertIn("PREVIEW_STALE", job["error"])
        self.assertEqual(called, [])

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

    def test_existing_submission_table_is_migrated_without_losing_rows(self):
        legacy_path = Path(self.temp_dir.name) / "legacy.db"
        connection = sqlite3.connect(legacy_path)
        try:
            connection.execute(
                """CREATE TABLE submissions (
                    submission_id TEXT PRIMARY KEY,
                    contributor_id TEXT NOT NULL,
                    original_name TEXT NOT NULL,
                    stored_path TEXT NOT NULL,
                    file_hash TEXT NOT NULL,
                    file_size INTEGER NOT NULL,
                    media_type TEXT NOT NULL,
                    metadata_json TEXT NOT NULL,
                    checks_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    submitted_at TEXT NOT NULL,
                    reviewed_at TEXT NOT NULL DEFAULT '',
                    reviewed_by TEXT NOT NULL DEFAULT '',
                    decision_note TEXT NOT NULL DEFAULT '',
                    accepted_paths_json TEXT NOT NULL DEFAULT '{}'
                )"""
            )
            connection.execute(
                """INSERT INTO submissions VALUES
                ('SUB_LEGACY', 'CTR_TEST', 'old.txt', 'uploads/old.txt', 'hash',
                 10, 'text/plain', '{}', '{}', 'accepted',
                 '2026-08-01 00:00:00', '', '', '', '{}')"""
            )
            connection.commit()
        finally:
            connection.close()
        migrated = ControlStore(legacy_path)
        row = migrated.get_submission("SUB_LEGACY")
        self.assertEqual(row["status"], "accepted")
        self.assertEqual(row["source_version_id"], "")
        self.assertEqual(row["inferred_metadata"], {})
        self.assertEqual(migrated.list_submission_events("SUB_LEGACY"), [])


class DashboardSummaryTests(unittest.TestCase):
    def test_vault_fingerprint_includes_review_plan_state(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            control = root / ".gigahistoria"
            plan_path = control / "review_plans" / "RP_TEST.json"
            plan_path.parent.mkdir(parents=True)
            plan_path.write_text('{"state":"planned"}', encoding="utf-8")
            with (
                patch.object(services, "VAULT_ROOT", root),
                patch.object(services, "CONTROL_ROOT", control),
            ):
                before = services.vault_fingerprint()
                plan_path.write_text('{"state":"dispatched"}', encoding="utf-8")
                after = services.vault_fingerprint()
            self.assertNotEqual(before, after)

    def test_invalidated_stage_plan_reselects_terminal_objects_for_review(self):
        payload = {
            "stage": "B2_segment",
            "source": "史记",
            "chapter": "项羽本纪",
            "batch_size": 500,
            "statuses": [],
            "limit": None,
            "dependencies": [],
        }
        plan = {
            "selection": {"stage": "B2_segment"},
            "object_count": 1,
            "batches": [
                {
                    "index": 1,
                    "batch_id": "RB_TEST",
                    "chapter_id": "CH_TEST",
                    "objects": [{}],
                    "depends_on_batch_id": [],
                }
            ],
        }
        readiness = {
            "stages": [{"stage": "B2_segment", "state": "invalidated"}]
        }
        with (
            patch.object(services, "workflow_readiness", return_value=readiness),
            patch.object(services, "create_review_plan", return_value=plan) as create,
        ):
            services.preview_review_plan(payload)
        self.assertEqual(
            create.call_args.args[4],
            ["draft_ai", "revised", "approved", "rejected"],
        )

    def test_dashboard_returns_all_plans_for_scrollable_list(self):
        plans = [
            {
                "plan_id": f"RP_{number}",
                "stage": "B1_chapter",
                "state": "archived",
                "batch_count": 1,
                "completed_batches": 1,
            }
            for number in range(12)
        ]
        readiness = {"stages": [], "next_action": {}}
        with (
            patch.object(services, "object_metrics", return_value=({}, {})),
            patch.object(services, "workflow_readiness", return_value=readiness),
            patch.object(services, "list_review_plans", return_value=plans),
            patch.object(services, "list_evidence_scopes", return_value=[]),
            patch.object(services, "generation_status", return_value={}),
        ):
            result = services.dashboard("史记", "項羽本紀")
        self.assertEqual(len(result["plans"]), 12)

    def test_stage_summary_uses_waiver_state_without_a_plan(self):
        readiness = {
            "stages": [
                {
                    "stage": "B11_cross_chapter_merge",
                    "state": "not_applicable",
                }
            ]
        }
        with patch.object(services, "list_review_plans", return_value=[]):
            rows = services.stage_summary(
                "史记",
                "項羽本紀",
                {"entity": 714},
                readiness,
            )
        b11 = next(row for row in rows if row["stage"] == "B11_cross_chapter_merge")
        self.assertEqual(b11["state"], "not_applicable")


class WorkflowGuidanceTests(unittest.TestCase):
    @staticmethod
    def readiness(completed: list[str] | None = None) -> dict:
        completed = completed or []
        rows = []
        for stage, (object_type, _layer) in services.PIPELINE_STAGES.items():
            rows.append(
                {
                    "stage": stage,
                    "object_type": object_type,
                    "state": "completed" if stage in completed else "not_started",
                    "ready": True,
                    "blocker": "",
                }
            )
        return {
            "scope": {"source": "史记", "chapter": "项羽本纪", "chapter_id": "ch_test"},
            "stages": rows,
        }

    def guide(self, *, counts=None, completed=None, plans=None, jobs=None, revisions=None):
        return services.workflow_guidance(
            "史记",
            "项羽本纪",
            counts or {"chapter": 1, "segment": 3},
            self.readiness(completed),
            plans or [],
            {"batch_count": 1},
            [],
            jobs or [],
            revisions or [],
        )

    def test_traceability_completion_recommends_b1_plan(self):
        guide = self.guide()
        self.assertEqual(guide["current_step"], "B1_chapter")
        self.assertEqual(guide["primary_action"]["action"], "create_plan")

    def test_empty_candidate_pool_recommends_source_entry(self):
        guide = services.workflow_guidance(
            "", "", {}, {"scope": {}, "stages": []}, [],
            {"batch_count": 0, "candidate_count": 0}, [], [], [],
        )
        self.assertEqual(guide["primary_action"]["page"], "submissions")
        self.assertEqual(guide["primary_action"]["action"], "record_sources")

    def test_candidate_pool_recommends_batch_import(self):
        guide = services.workflow_guidance(
            "", "", {}, {"scope": {}, "stages": []}, [],
            {"batch_count": 0, "candidate_count": 1}, [], [], [],
        )
        self.assertEqual(guide["primary_action"]["page"], "generate")
        self.assertEqual(guide["primary_action"]["action"], "confirm_ingestion")

    def test_review_lifecycle_recommends_exact_pending_action(self):
        expected = {
            "planned": "dispatch",
            "reviewing": "refresh",
            "review_completed": "apply",
            "applied": "archive",
        }
        for state, action in expected.items():
            with self.subTest(state=state):
                guide = self.guide(
                    plans=[{
                        "plan_id": "RP_B1",
                        "stage": "B1_chapter",
                        "state": state,
                        "object_count": 1,
                    }]
                )
                self.assertEqual(guide["primary_action"]["action"], action)
                self.assertEqual(guide["primary_action"]["params"]["plan_id"], "RP_B1")

    def test_applied_b1_must_archive_before_b2(self):
        guide = self.guide(
            counts={"chapter": 1, "segment": 3},
            plans=[{
                "plan_id": "RP_B1",
                "stage": "B1_chapter",
                "state": "applied",
                "object_count": 1,
            }],
        )
        self.assertEqual(guide["current_step"], "B1_chapter")
        self.assertEqual(guide["primary_action"]["action"], "archive")

    def test_revision_and_active_job_take_priority(self):
        revision = self.guide(
            revisions=[{"queue_id": "RQ_1", "pipeline_stage": "B1_chapter"}]
        )
        self.assertEqual(revision["state"], "needs_revision")
        active = self.guide(
            jobs=[{
                "job_id": "JOB_1", "state": "running", "operation": "generation.traceability",
                "payload": {"source": "史记", "chapter": "项羽本纪"},
            }],
            revisions=[{"queue_id": "RQ_1", "pipeline_stage": "B1_chapter"}],
        )
        self.assertEqual(active["current_step"], "job")

    def test_latest_failed_job_remains_visible_until_a_newer_result_exists(self):
        failed = {
            "job_id": "JOB_FAILED",
            "state": "failed",
            "operation": "generation.traceability",
            "error": "input changed",
            "payload": {"source": "史记", "chapter": "项羽本纪"},
        }
        guide = self.guide(jobs=[failed])
        self.assertEqual(guide["state"], "failed")
        self.assertEqual(guide["primary_action"]["action"], "view_job")

        succeeded = {**failed, "job_id": "JOB_OK", "state": "completed", "error": ""}
        recovered = self.guide(jobs=[succeeded, failed])
        self.assertNotEqual(recovered["state"], "failed")

    def test_semantic_generation_and_b11_special_actions(self):
        element = self.guide(
            counts={"chapter": 1, "segment": 3},
            completed=["B1_chapter", "B2_segment"],
        )
        self.assertEqual(element["primary_action"]["action"], "extract_element")
        before_b11 = [stage for stage in services.PIPELINE_STAGES if stage != "B11_cross_chapter_merge" and stage != "P1_package_delivery"]
        b11 = self.guide(
            counts={"chapter": 1, "segment": 3, "entity": 20},
            completed=before_b11,
        )
        self.assertEqual(b11["current_step"], "B11_cross_chapter_merge")
        self.assertEqual(b11["primary_action"]["action"], "handle_b11")

    def test_every_pipeline_stage_has_an_explicit_next_action(self):
        object_counts = {
            "chapter": 1,
            "segment": 3,
            "element": 5,
            "corpus_segment": 4,
            "entity": 2,
            "relation": 2,
            "evidence": 2,
            "confidence_assessment": 2,
            "term": 1,
            "package_manifest": 1,
        }
        stages = list(services.PIPELINE_STAGES)
        for index, stage in enumerate(stages):
            with self.subTest(stage=stage):
                guide = self.guide(counts=object_counts, completed=stages[:index])
                self.assertEqual(guide["current_step"], stage)
                self.assertTrue(guide["primary_action"].get("action"))
                expected = {
                    "B6_entity": "govern_entity",
                    "B11_cross_chapter_merge": "handle_b11",
                }.get(stage, "create_plan")
                self.assertEqual(guide["primary_action"]["action"], expected)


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

    def test_capabilities_expose_offline_reason_and_remote_review_gate_is_hard(self):
        offline = {
            "actor_role": "admin",
            "feishu_mode": "disabled",
            "feishu_available": False,
            "feishu_reasons": ["当前实例为离线模式"],
            "review_remote_actions": False,
            "reviewer_search": False,
            "reviewer_search_reason": "当前实例为离线模式",
            "review_local_actions": True,
            "model_calls": True,
            "source_uploads": True,
        }
        with patch("app.main.runtime_capabilities", return_value=offline):
            response = self.client.get("/api/capabilities", headers=self.headers)
            self.assertEqual(response.status_code, 200)
            self.assertFalse(response.json()["feishu_available"])
            blocked = self.client.post(
                "/api/review-plans/missing/dispatch-preview",
                headers=self.headers,
                json={"batches": "", "reviewer_id": ""},
            )
            self.assertEqual(blocked.status_code, 409)
            self.assertIn("离线模式", blocked.text)

    def test_local_review_action_is_not_blocked_by_offline_gate(self):
        offline = {
            "actor_role": "admin",
            "feishu_mode": "disabled",
            "feishu_available": False,
            "feishu_reasons": ["当前实例为离线模式"],
        }
        with (
            patch("app.main.runtime_capabilities", return_value=offline),
            patch("app.main.review_action_preview", return_value={"objects": 1}),
        ):
            response = self.client.post(
                "/api/review-plans/plan/apply-preview",
                headers=self.headers,
                json={"batches": "", "reviewer_id": ""},
            )
            self.assertEqual(response.status_code, 200, response.text)

    def test_named_roles_are_enforced_and_tokens_can_be_revoked(self):
        created = self.client.post(
            "/api/operators",
            headers=self.headers,
            json={"display_name": "只读同事", "role": "viewer"},
        )
        self.assertEqual(created.status_code, 200, created.text)
        row = created.json()
        viewer_headers = {"X-Session-Token": row["access_token"]}
        identity = self.client.get("/api/operator", headers=viewer_headers)
        self.assertEqual(identity.status_code, 200)
        self.assertEqual(identity.json()["actor_role"], "viewer")
        denied = self.client.post("/api/validation/local", headers=viewer_headers)
        self.assertEqual(denied.status_code, 403)
        disabled = self.client.post(
            f"/api/operators/{row['operator_id']}/disable", headers=self.headers
        )
        self.assertEqual(disabled.status_code, 200)
        self.assertEqual(
            self.client.get("/api/operator", headers=viewer_headers).status_code, 401
        )

    def test_operator_cannot_change_instance_configuration(self):
        created = self.client.post(
            "/api/operators",
            headers=self.headers,
            json={"display_name": "执行同事", "role": "operator"},
        ).json()
        operator_headers = {"X-Session-Token": created["access_token"]}
        denied = self.client.post(
            "/api/system/configuration/preview",
            headers=operator_headers,
            json={
                "database_home": self.temp_dir.name,
                "feishu_mode": "disabled",
                "feishu_config_path": "",
            },
        )
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(
            self.client.get("/api/contributors", headers=operator_headers).status_code,
            200,
        )

    def test_review_manager_cannot_run_generation(self):
        created = self.client.post(
            "/api/operators",
            headers=self.headers,
            json={"display_name": "审核负责人", "role": "review_manager"},
        ).json()
        manager_headers = {"X-Session-Token": created["access_token"]}
        denied = self.client.post(
            "/api/generation/traceability/preview",
            headers=manager_headers,
            json={"source": "史记", "chapter": "项羽本纪", "limit": None},
        )
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(
            self.client.get("/api/review-plans", headers=manager_headers).status_code,
            200,
        )

    def test_background_job_keeps_initiating_actor(self):
        created = self.client.post(
            "/api/operators",
            headers=self.headers,
            json={"display_name": "任务发起人", "role": "operator"},
        ).json()
        operator_headers = {"X-Session-Token": created["access_token"]}
        payload = {"source": "史记", "chapter": "项羽本纪", "limit": None}
        with (
            patch("app.main.preview_generation", return_value={"counts": {"chapter": 1}}),
            patch("app.main.execute_generation", return_value={"chapter": 1}),
        ):
            preview = self.client.post(
                "/api/generation/traceability/preview",
                headers=operator_headers,
                json=payload,
            ).json()
            execute = self.client.post(
                "/api/generation/traceability/execute",
                headers=operator_headers,
                json={
                    **payload,
                    "preview_token": preview["preview_token"],
                    "accepted": True,
                    "impact_count": preview["impact_count"],
                },
            )
            self.assertEqual(execute.status_code, 200, execute.text)
            job_id = execute.json()["job_id"]
            for _ in range(50):
                job = self.client.get(f"/api/jobs/{job_id}", headers=self.headers).json()
                if job["state"] == "completed":
                    break
                time.sleep(0.02)
        with self.app.state.store.connect() as connection:
            job_actor = connection.execute(
                "SELECT actor_id, actor_role FROM jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
            audit_actor = connection.execute(
                """SELECT actor_id, actor_role FROM ui_audit
                WHERE operation = 'generation.traceability' ORDER BY created_at DESC LIMIT 1"""
            ).fetchone()
        self.assertEqual(job_actor["actor_id"], created["operator_id"])
        self.assertEqual(job_actor["actor_role"], "operator")
        self.assertEqual(audit_actor["actor_id"], created["operator_id"])

    def test_instance_configuration_can_only_be_changed_from_loopback(self):
        payload = {
            "database_home": str(Path(self.temp_dir.name)),
            "feishu_mode": "disabled",
            "feishu_config_path": "",
        }
        with patch(
            "app.main.preview_instance_config",
            return_value={"can_execute": True, "changed": 1},
        ):
            remote = self.client.post(
                "/api/system/configuration/preview",
                headers=self.headers,
                json=payload,
            )
            loopback_client = TestClient(
                self.app,
                client=("127.0.0.1", 50000),
            )
            local = loopback_client.post(
                "/api/system/configuration/preview",
                headers=self.headers,
                json=payload,
            )
        self.assertEqual(remote.status_code, 403)
        self.assertEqual(local.status_code, 200)

    def test_element_model_configuration_does_not_audit_api_keys(self):
        payload = {
            "models": [
                {
                    "slot": slot,
                    "provider": "openai",
                    "base_url": "https://api.example.com/v1",
                    "model": f"model-{slot}",
                    "api_key_env": "",
                    "api_key": f"secret-{slot}",
                    "timeout_seconds": 90,
                }
                for slot in ("model1", "model2")
            ]
        }
        public = {
            "prompt_version": "element-dual-v1",
            "models": [
                {**row, "key_configured": True, "key_source": "session"}
                for row in payload["models"]
                for row in [{key: value for key, value in row.items() if key != "api_key"}]
            ],
        }
        with patch("app.main.save_model_configuration", return_value=public):
            response = self.client.put(
                "/api/element/models", headers=self.headers, json=payload
            )
        self.assertEqual(response.status_code, 200)
        with self.app.state.store.connect() as connection:
            audit = connection.execute(
                "SELECT payload_json FROM ui_audit WHERE operation = 'element.models.configure'"
            ).fetchone()["payload_json"]
        self.assertNotIn("secret-model1", audit)
        self.assertNotIn("secret-model2", audit)

    def test_element_extraction_uses_preview_and_background_job(self):
        payload = {"source": "史记", "chapter": "项羽本纪", "limit": 2}
        with (
            patch(
                "app.main.preview_ai_extraction",
                return_value={"object_count": 2, "segments": 2, "model_calls": 4},
            ),
            patch(
                "app.main.run_ai_extraction",
                return_value={"segments": 2, "element": 6},
            ),
        ):
            preview = self.client.post(
                "/api/element/extract/preview", headers=self.headers, json=payload
            )
            self.assertEqual(preview.status_code, 200)
            body = preview.json()
            execute = self.client.post(
                "/api/element/extract/execute",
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
                job = self.client.get(
                    f"/api/jobs/{job_id}", headers=self.headers
                ).json()
                if job["state"] == "completed":
                    break
                time.sleep(0.02)
            self.assertEqual(job["state"], "completed")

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
                200,
            )
            self.assertEqual(
                limited_client.get(
                    "/api/health", headers={"X-Session-Token": "wrong"}
                ).status_code,
                401,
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

    def test_bootstrap_preview_preserves_human_registration_fields(self):
        payload = {
            "source": "",
            "chapter": "",
            "limit": None,
            "batch_name": "首批正式登记",
            "source_scope": "史记、汉书",
            "description": "正式导入范围已由操作人确认。",
            "selected_sources": ["史记", "汉书"],
            "include_in_base_sources": ["史记"],
        }
        with patch(
            "app.main.preview_generation",
            return_value={"counts": {"ingestion_batches": 1, "sources": 2}},
        ) as preview_generation_mock:
            response = self.client.post(
                "/api/generation/bootstrap/preview",
                headers=self.headers,
                json=payload,
            )
        self.assertEqual(response.status_code, 200)
        preview_generation_mock.assert_called_once_with(
            "bootstrap",
            **payload,
            selected_candidate_ids=None,
            traceability_sources=None,
            target_chapter="",
            ingestion_batch_id="",
        )

    def test_bootstrap_preview_impact_counts_created_objects_only(self):
        with patch(
            "app.services.bootstrap_sources",
            return_value={
                "batch_id": "ib_test",
                "ingestion_batches": 1,
                "sources": 6,
                "sources_created": 2,
                "raw_files": 6,
                "included_in_base": 6,
            },
        ):
            result = services.preview_generation(
                "bootstrap",
                "",
                "",
                None,
                "正式登记",
                "六种史料",
                "范围已确认",
                ["史记"],
            )
        self.assertEqual(result["object_count"], 3)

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
    @staticmethod
    def register_upload(root: Path, title: str) -> None:
        raw_path = root / "raw" / f"{title}.txt"
        registry = root / ".gigahistoria" / "source_uploads" / f"{title}.json"
        registry.parent.mkdir(parents=True, exist_ok=True)
        registry.write_text(
            json.dumps(
                {
                    "submission_id": f"SUB_{title}",
                    "title": title,
                    "raw_path": raw_path.relative_to(root).as_posix(),
                    "raw_hash": sha256_file(raw_path),
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

    def test_unknown_source_becomes_eligible_after_catalog_configuration(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            raw = root / "raw"
            raw.mkdir()
            (raw / "新史料.txt").write_text("足够用于登记的新史料正文。" * 8, encoding="utf-8")
            self.register_upload(root, "新史料")
            catalog = root / ".gigahistoria" / "config" / "source_profiles.json"
            with (
                patch("bootstrap_workflow.VAULT_ROOT", root),
                patch("bootstrap_workflow.CONTROL_ROOT", root / ".gigahistoria"),
                patch("source_catalog.CATALOG_PATH", catalog),
            ):
                before = list_import_candidates()[0]
                self.assertEqual(before["status"], "profile_missing")
                save_source_entry(
                    "新史料",
                    {
                        "author": "待定",
                        "period": "待定",
                        "classification": "D_文学演绎",
                        "genre": "other",
                        "responsibility": "zhuan",
                    },
                )
                after = list_import_candidates()[0]
        self.assertEqual(after["status"], "new")
        self.assertTrue(after["eligible"])
        self.assertTrue(after["profile"]["subdir"].startswith("src_user_"))

    def test_bootstrap_registers_only_selected_import_sources(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            raw = root / "raw"
            raw.mkdir()
            (raw / "史记.txt").write_text("项羽本纪", encoding="utf-8")
            (raw / "汉书.txt").write_text("高帝纪", encoding="utf-8")
            self.register_upload(root, "史记")
            self.register_upload(root, "汉书")
            with (
                patch("bootstrap_workflow.VAULT_ROOT", root),
                patch("bootstrap_workflow.CONTROL_ROOT", root / ".gigahistoria"),
            ):
                result = bootstrap_sources(
                    True,
                    "单一来源批次",
                    "史记",
                    "只登记本次选择的来源",
                    ["史记"],
                    ["史记"],
                )
        self.assertEqual(result["sources"], 1)
        self.assertEqual(result["raw_files"], 1)
        self.assertEqual(result["available_raw_files"], 2)

    def test_same_work_cannot_import_two_versions_in_one_batch(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            candidate_root = root / ".gigahistoria" / "candidates"
            registry_root = root / ".gigahistoria" / "source_uploads"
            candidate_root.mkdir(parents=True)
            registry_root.mkdir(parents=True)
            for index in (1, 2):
                candidate_id = f"SUB_VERSION_{index}"
                text_path = candidate_root / candidate_id / "normalized.txt"
                text_path.parent.mkdir()
                text_path.write_text(f"项羽本纪第{index}版正文。" * 8, encoding="utf-8")
                (registry_root / f"{candidate_id}.json").write_text(
                    json.dumps(
                        {
                            "submission_id": candidate_id,
                            "title": "史记",
                            "candidate_path": text_path.relative_to(root).as_posix(),
                            "status": "accepted",
                            "source_work_id": "SW_SHIJI",
                            "source_version_id": f"SV_SHIJI_{index}",
                        },
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )
            with (
                patch("bootstrap_workflow.VAULT_ROOT", root),
                patch("bootstrap_workflow.CONTROL_ROOT", root / ".gigahistoria"),
            ):
                with self.assertRaisesRegex(RuntimeError, "一个批次只能导入一个版本"):
                    bootstrap_sources(
                        True,
                        "冲突版本批次",
                        "史记",
                        "不应允许",
                        [],
                        selected_candidate_ids=["SUB_VERSION_1", "SUB_VERSION_2"],
                    )

    def test_bootstrap_batches_are_immutable_and_reuse_existing_source(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            raw = root / "raw"
            raw.mkdir()
            source_file = raw / "史记.txt"
            source_file.write_text("项羽本纪第一版", encoding="utf-8")
            self.register_upload(root, "史记")
            control = root / ".gigahistoria"
            with (
                patch("bootstrap_workflow.VAULT_ROOT", root),
                patch("bootstrap_workflow.CONTROL_ROOT", control),
            ):
                first = bootstrap_sources(
                    False,
                    "第一批",
                    "错误的人工范围",
                    "首次导入",
                    ["史记"],
                    ["史记"],
                )
                source_path = root / "01_source" / "史记.md"
                first_fields, _ = read_note(source_path)
                first_batch_link = first_fields["batch_id"]
                candidates = list_import_candidates()
                self.assertEqual(candidates[0]["status"], "imported")
                with self.assertRaisesRegex(RuntimeError, "不可导入材料"):
                    bootstrap_sources(
                        True, "重复批次", "史记", "相同文件", [], ["史记"]
                    )

                source_file.write_text("项羽本纪第二版", encoding="utf-8")
                changed = list_import_candidates()
                self.assertEqual(changed[0]["status"], "changed")
                second = bootstrap_sources(
                    False,
                    "第二批",
                    "仍应由脚本派生",
                    "内容更新",
                    [],
                    ["史记"],
                )
                second_fields, _ = read_note(source_path)
                notes = list((root / "00_inbox").rglob("*.md"))
                runs = list((control / "generation_runs" / "bootstrap").glob("*.json"))
                frozen_versions = list((control / "import_assets").glob("*/normalized.txt"))
        self.assertNotEqual(first["batch_id"], second["batch_id"])
        self.assertEqual(len(notes), 2)
        self.assertEqual(len(runs), 2)
        self.assertEqual(len(frozen_versions), 2)
        self.assertEqual(second["sources_created"], 0)
        self.assertEqual(second["sources_reused"], 1)
        self.assertEqual(second_fields["batch_id"], first_batch_link)
        self.assertTrue(second_fields["include_in_base"])

    def test_ingestion_batch_cancel_is_blocked_by_downstream_then_auditable(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            raw = root / "raw"
            raw.mkdir()
            (raw / "史记.txt").write_text("项羽本纪第一版", encoding="utf-8")
            self.register_upload(root, "史记")
            control = root / ".gigahistoria"
            with (
                patch("bootstrap_workflow.VAULT_ROOT", root),
                patch("bootstrap_workflow.CONTROL_ROOT", control),
            ):
                batch = bootstrap_sources(
                    False, "待作废批次", "史记", "测试作废门禁", [], ["史记"]
                )
                source_fields, _ = read_note(root / "01_source" / "史记.md")
                downstream = root / "02_source_file" / "test.md"
                write_note(
                    downstream,
                    {
                        "type": "source_file",
                        "source_id": f"[[{source_fields['source_id']}|史记]]",
                    },
                    "# test",
                    False,
                )
                blocked = cancel_ingestion_batch(batch["batch_id"], True)
                self.assertFalse(blocked["can_execute"])
                downstream.unlink()
                cancelled = cancel_ingestion_batch(batch["batch_id"], False)
                self.assertEqual(cancelled["status"], "cancelled")
                self.assertEqual(list_ingestion_batches()[0]["status"], "cancelled")

    def test_traceability_rejects_sources_outside_selected_batch(self):
        with (
            patch(
                "app.services.get_ingestion_batch",
                return_value={"sources": [{"title": "史记"}]},
            ),
            self.assertRaisesRegex(ValueError, "不属于所选导入批次"),
        ):
            services.preview_generation(
                "traceability",
                "",
                "",
                None,
                traceability_sources=["汉书"],
                target_chapter="高帝纪",
                ingestion_batch_id="ib_only_shiji",
            )

    def test_traceability_requires_explicit_scope_and_aggregates_selected_sources(self):
        with self.assertRaisesRegex(ValueError, "导入批次"):
            services.preview_generation("traceability", "", "", None)

        with (
            patch(
                "app.services.get_ingestion_batch",
                return_value={"sources": [{"title": "史记"}, {"title": "汉书"}]},
            ),
            patch(
                "app.services.generate_traceability",
                side_effect=[{"chapter": 1, "segment": 3}, {"chapter": 1, "segment": 2}],
            ) as generate,
        ):
            result = services.preview_generation(
                "traceability",
                "",
                "",
                None,
                traceability_sources=["史记", "汉书"],
                target_chapter="项羽本纪",
                ingestion_batch_id="ib_test",
            )
        self.assertEqual(result["counts"], {"chapter": 2, "segment": 5})
        self.assertEqual(
            generate.call_args_list,
            [
                unittest.mock.call(True, "史记", "项羽本纪", raw_path_override=None),
                unittest.mock.call(True, "汉书", "项羽本纪", raw_path_override=None),
            ],
        )

    def test_traceability_rejects_unmatched_target_chapter(self):
        with (
            patch(
                "app.services.get_ingestion_batch",
                return_value={"sources": [{"title": "史记"}, {"title": "汉书"}]},
            ),
            patch(
                "app.services.generate_traceability",
                side_effect=[{"chapter": 1, "segment": 3}, {"chapter": 0, "segment": 0}],
            ),
            self.assertRaisesRegex(ValueError, "未在以下史籍中识别到: 汉书"),
        ):
            services.preview_generation(
                "traceability",
                "",
                "",
                None,
                traceability_sources=["史记", "汉书"],
                target_chapter="项羽本纪",
                ingestion_batch_id="ib_test",
            )

    def test_semantic_generation_refuses_unscoped_execution(self):
        with self.assertRaisesRegex(ValueError, "锁定史籍和篇章"):
            services.execute_generation("semantic", "史记", "", None)

    def test_b11_waiver_requires_completed_b10_gate(self):
        payload = {
            "stage": "B11_cross_chapter_merge",
            "chapter_id": "CH_TEST",
            "reason": "单篇章且没有归并候选",
            "source": "史记",
        }
        chapter_rows = [{"chapter_id": "CH_TEST", "title": "项羽本纪"}]
        with (
            patch("app.services.list_chapters", return_value=chapter_rows),
            patch("app.services.show_stage_gate", side_effect=[[], []]),
            self.assertRaisesRegex(ValueError, "B10 完成"),
        ):
            services.maintenance_preview("stage-waive", payload)
        with (
            patch("app.services.list_chapters", return_value=chapter_rows),
            patch(
                "app.services.show_stage_gate",
                side_effect=[[], [{"stage": "B10_term", "state": "completed"}]],
            ),
        ):
            result = services.maintenance_preview("stage-waive", payload)
        self.assertEqual(result["state"], "not_applicable")

    def test_b11_waiver_refuses_an_existing_terminal_gate(self):
        payload = {
            "stage": "B11_cross_chapter_merge",
            "chapter_id": "CH_TEST",
            "reason": "重复登记",
            "source": "史记",
        }
        with (
            patch(
                "app.services.show_stage_gate",
                return_value=[{"stage": "B11_cross_chapter_merge", "state": "not_applicable"}],
            ),
            self.assertRaisesRegex(ValueError, "不能重复登记"),
        ):
            services.maintenance_preview("stage-waive", payload)

    def test_completed_stage_cannot_create_another_review_plan(self):
        payload = {"stage": "B2_segment", "source": "史记", "chapter": "项羽本纪"}
        with (
            patch(
                "app.services.workflow_readiness",
                return_value={"stages": [{"stage": "B2_segment", "state": "completed"}]},
            ),
            self.assertRaisesRegex(ValueError, "已经完成"),
        ):
            services.preview_review_plan(payload)

    def test_b11_waiver_refuses_multi_chapter_scope(self):
        payload = {
            "stage": "B11_cross_chapter_merge",
            "chapter_id": "CH_TEST",
            "reason": "不应接受",
            "source": "史记",
        }
        with patch(
            "app.services.list_chapters",
            return_value=[
                {"chapter_id": "CH_TEST", "title": "项羽本纪"},
                {"chapter_id": "CH_OTHER", "title": "高祖本纪"},
            ],
        ), self.assertRaisesRegex(ValueError, "恰好包含一个"):
            services.maintenance_preview("stage-waive", payload)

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
        with (
            patch("app.services.read_plan", return_value=plan),
            self.assertRaisesRegex(ValueError, "beginning with 'ou_'"),
        ):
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

    def test_duplicate_evidence_scope_is_not_executable(self):
        definition = {
            "name": "测试范围",
            "target": {"source": "史记", "chapter": "项羽本纪"},
            "sources": [
                {"source": "史记集解", "chapters": ["项羽本纪"], "required": True}
            ],
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            control = Path(temp_dir) / ".gigahistoria"
            with patch("app.services.CONTROL_ROOT", control):
                first = services.preview_evidence_scope(definition)
                scope_root = control / "evidence_scopes"
                scope_root.mkdir(parents=True)
                (scope_root / f"{first['scope_id']}.json").write_text("{}", encoding="utf-8")
                duplicate = services.preview_evidence_scope(definition)
                with self.assertRaisesRegex(ValueError, "已存在"):
                    services.execute_evidence_scope(definition)
        self.assertFalse(duplicate["can_execute"])

    def test_review_preview_validates_reviewer_against_feishu(self):
        plan = {
            "plan_id": "RP_TEST",
            "state": "planned",
            "selection": {"stage": "B2_segment"},
            "batches": [
                {"index": 1, "batch_id": "RB_TEST", "state": "planned", "objects": [{}]}
            ],
        }
        client = unittest.mock.MagicMock()
        client.run.return_value = {
            "data": {
                "users": [
                    {
                        "open_id": "ou_2fa68a420f626e2e0a3d38cdba2dd4d8",
                        "localized_name": "xyber",
                        "is_activated": True,
                    }
                ]
            }
        }
        with (
            patch("app.services.read_plan", return_value=plan),
            patch("app.services.create_review_client", return_value=client),
            patch(
                "reviewer_directory.list_reviewers",
                return_value=[
                    {
                        "name": "xyber",
                        "open_id": "ou_2fa68a420f626e2e0a3d38cdba2dd4d8",
                        "status": "active",
                    }
                ],
            ),
            patch(
                "app.services.dispatch_review_plan",
                return_value={"batches": 1, "objects": 1, "failed": 0, "blocked": 0},
            ),
        ):
            result = services.review_action_preview(
                "RP_TEST",
                "dispatch",
                reviewer_id="ou_2fa68a420f626e2e0a3d38cdba2dd4d8",
            )
        self.assertEqual(result["reviewer"]["name"], "xyber")

    def test_review_preview_rejects_unknown_reviewer(self):
        plan = {
            "plan_id": "RP_TEST",
            "state": "planned",
            "selection": {"stage": "B2_segment"},
            "batches": [
                {"index": 1, "batch_id": "RB_TEST", "state": "planned", "objects": [{}]}
            ],
        }
        with (
            patch("app.services.read_plan", return_value=plan),
            patch("reviewer_directory.list_reviewers", return_value=[]),
            self.assertRaisesRegex(ValueError, "审核人目录"),
        ):
            services.review_action_preview(
                "RP_TEST", "dispatch", reviewer_id="ou_missing"
            )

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
            (root / ".gigahistoria" / "review_history" / "rollbacks.ndjson").write_text(
                json.dumps(
                    {
                        "rollback_id": "RBK_TEST",
                        "review_event_id": "REV_TEST",
                        "rolled_back_at": "2026-08-03 12:00:00",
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
        self.assertTrue(rows[0]["rolled_back"])
        self.assertEqual(len(rows), 1)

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

    def test_current_evidence_scope_reports_completed_artifacts(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            control = root / ".gigahistoria"
            scopes = control / "evidence_scopes"
            snapshots = control / "evidence_snapshots"
            candidates = control / "evidence_candidates" / "ECS_TEST"
            scopes.mkdir(parents=True)
            snapshots.mkdir(parents=True)
            candidates.mkdir(parents=True)
            (scopes / "ES_TEST.json").write_text(
                json.dumps({"scope_id": "ES_TEST", "target": {}}), encoding="utf-8"
            )
            (snapshots / "ECS_TEST.json").write_text(
                json.dumps(
                    {
                        "snapshot_id": "ECS_TEST",
                        "scope_id": "ES_TEST",
                        "complete": True,
                        "corpus_split_policy_version": 2,
                        "hash_policy_version": 2,
                    }
                ),
                encoding="utf-8",
            )
            (candidates / "candidate.json").write_text("{}", encoding="utf-8")
            write_note(
                root / "09_confidence_assessment" / "asm_test.md",
                {"type": "confidence_assessment", "assessment_id": "ASM_TEST"},
                "- CoverageSnapshot: ECS_TEST",
            )
            write_note(
                root / "12_package_manifest" / "pkg_test.md",
                {
                    "type": "package_manifest",
                    "package_id": "PKG_TEST",
                    "evidence_snapshot_id": "ECS_TEST",
                },
                "",
            )
            with (
                patch("app.services.VAULT_ROOT", root),
                patch("app.services.CONTROL_ROOT", control),
            ):
                rows = services.list_evidence_scopes()
        row = rows[0]
        self.assertTrue(row["latest_complete"])
        self.assertTrue(row["latest_hash_policy_current"])
        self.assertEqual(row["candidate_count"], 1)
        self.assertEqual(row["assessment_count"], 1)
        self.assertEqual(row["package_count"], 1)

    def test_publish_preview_marks_zero_changes_as_not_executable(self):
        with patch("app.services.publish_objects", return_value={"publishable": 0, "published": 0}):
            result = services.maintenance_preview(
                "publish", {"source": "史记", "chapter": "项羽本纪"}
            )
        self.assertFalse(result["can_execute"])


if __name__ == "__main__":
    unittest.main()
