from __future__ import annotations

import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

from app import remote_agent
from app.remote_agent import AgentConfig, AgentError, execute_allowlisted, run_once, set_local_decision, sync_pending


class FakeClient:
    def __init__(self, jobs, fail_result_once=False):
        self.jobs = jobs
        self.leases = []
        self.results = []
        self.fail_result_once = fail_result_once

    def pending(self):
        return self.jobs

    def lease(self, job_id, local_approved):
        self.leases.append((job_id, local_approved))
        job = next(job for job in self.jobs if job["job_id"] == job_id)
        job["state"] = "leased"
        return job

    def result(self, job_id, succeeded, result, error=""):
        if self.fail_result_once:
            self.fail_result_once = False
            raise AgentError("temporary network failure")
        self.results.append((job_id, succeeded, result, error))
        self.jobs = []
        return {"job_id": job_id}


def test_agent_requires_https_and_long_secret():
    with pytest.raises(AgentError):
        AgentConfig("http://example.test", "agent", "x" * 40).validate()
    with pytest.raises(AgentError):
        AgentConfig("https://example.test", "agent", "short").validate()
    AgentConfig("https://example.test", "agent", "x" * 40).validate()


def test_allowlist_rejects_unknown_operation_and_payload_keys():
    with pytest.raises(AgentError):
        execute_allowlisted("shell.execute", {})
    with pytest.raises(AgentError):
        execute_allowlisted("dashboard.snapshot", {"path": "C:/Windows"})


def test_allowlist_accepts_relation_generation_without_shell_access():
    payload = {"kind": "relation", "source": "史记", "chapter": "项羽本纪", "limit": None}
    with patch.object(remote_agent, "preview_generation", return_value={"object_count": 3}) as preview:
        result = execute_allowlisted("generation.preview", payload)
    assert result == {"object_count": 3}
    preview.assert_called_once_with("relation", "史记", "项羽本纪", None)


def test_read_job_executes_without_local_approval():
    jobs = [{
        "job_id": "JOB_READ",
        "operation": "dashboard.snapshot",
        "payload": {},
        "requires_local_approval": False,
        "state": "approved",
    }]
    client = FakeClient(jobs)
    with tempfile.TemporaryDirectory() as temp_dir, patch.object(
        remote_agent, "INBOX_PATH", Path(temp_dir) / "inbox.json"
    ), patch.object(remote_agent, "execute_allowlisted", return_value={"ok": True}), patch.object(
        remote_agent, "workflow_lock"
    ):
        result = run_once(client)
    assert result["state"] == "succeeded"
    assert client.leases == [("JOB_READ", False)]
    assert client.results[0][1] is True


def test_write_job_waits_for_explicit_local_approval():
    jobs = [{
        "job_id": "JOB_WRITE",
        "operation": "generation.execute",
        "payload": {"kind": "semantic"},
        "requires_local_approval": True,
        "state": "approved",
    }]
    client = FakeClient(jobs)
    with tempfile.TemporaryDirectory() as temp_dir, patch.object(
        remote_agent, "INBOX_PATH", Path(temp_dir) / "inbox.json"
    ), patch.object(remote_agent, "execute_allowlisted", return_value={"ok": True}), patch.object(
        remote_agent, "workflow_lock"
    ):
        assert run_once(client)["state"] == "idle"
        sync_pending(client)
        set_local_decision("JOB_WRITE", "approved")
        assert run_once(client)["state"] == "succeeded"
    assert client.leases == [("JOB_WRITE", True)]


def test_completed_result_is_retried_without_reexecuting_job():
    jobs = [{
        "job_id": "JOB_RETRY",
        "operation": "dashboard.snapshot",
        "payload": {},
        "requires_local_approval": False,
        "state": "approved",
    }]
    client = FakeClient(jobs, fail_result_once=True)
    with tempfile.TemporaryDirectory() as temp_dir, patch.object(
        remote_agent, "INBOX_PATH", Path(temp_dir) / "inbox.json"
    ), patch.object(remote_agent, "execute_allowlisted", return_value={"ok": True}) as execute, patch.object(
        remote_agent, "workflow_lock"
    ):
        assert run_once(client)["state"] == "report_pending"
        assert run_once(client)["state"] == "reported"
    assert execute.call_count == 1
    assert len(client.leases) == 1
