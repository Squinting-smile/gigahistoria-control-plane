from __future__ import annotations

import json
from pathlib import Path
import secrets
import time

from fastapi.testclient import TestClient
import pytest

from control_plane.config import Settings
from control_plane.main import create_app
from control_plane.security import agent_signature


ADMIN_EMAIL = "admin@example.test"
ADMIN_PASSWORD = "correct-horse-battery-staple"
AGENT_ID = "test-agent"
AGENT_SECRET = "test-agent-secret-that-is-longer-than-32-characters"


@pytest.fixture()
def client(tmp_path: Path):
    settings = Settings(
        environment="test",
        database_url=f"sqlite:///{tmp_path / 'control.db'}",
        public_origin="http://testserver",
        session_hours=8,
        secure_cookies=False,
        bootstrap_admin_email=ADMIN_EMAIL,
        bootstrap_admin_password=ADMIN_PASSWORD,
        agent_id=AGENT_ID,
        agent_secret=AGENT_SECRET,
    )
    with TestClient(create_app(settings)) as value:
        yield value


def login(client: TestClient, email: str = ADMIN_EMAIL, password: str = ADMIN_PASSWORD) -> str:
    response = client.post("/api/auth/login", json={"email": email, "password": password})
    assert response.status_code == 200
    return response.json()["user"]["csrf_token"]


def signed(client: TestClient, method: str, path: str, payload=None, *, nonce: str | None = None):
    body = b"" if payload is None else json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    timestamp = str(int(time.time()))
    nonce = nonce or secrets.token_urlsafe(24)
    headers = {
        "Content-Type": "application/json",
        "X-Agent-Id": AGENT_ID,
        "X-Agent-Timestamp": timestamp,
        "X-Agent-Nonce": nonce,
        "X-Agent-Signature": agent_signature(AGENT_SECRET, method, path, timestamp, nonce, body),
    }
    return client.request(method, path, content=body if payload is not None else None, headers=headers)


def test_auth_csrf_role_and_user_creation(client: TestClient):
    csrf = login(client)
    assert client.post("/api/users", json={}).status_code == 403
    response = client.post(
        "/api/users",
        headers={"X-CSRF-Token": csrf},
        json={
            "email": "operator@example.test",
            "display_name": "Operator",
            "role": "operator",
            "password": "another-secure-password",
        },
    )
    assert response.status_code == 200
    assert response.json()["role"] == "operator"


def test_write_job_requires_cloud_and_local_approval(client: TestClient):
    csrf = login(client)
    created = client.post(
        "/api/jobs",
        headers={"X-CSRF-Token": csrf},
        json={"operation": "generation.execute", "payload": {"kind": "semantic"}},
    ).json()
    assert created["state"] == "awaiting_cloud_approval"
    approved = client.post(
        f"/api/jobs/{created['job_id']}/approve", headers={"X-CSRF-Token": csrf}, json={}
    )
    assert approved.status_code == 200
    pending = signed(client, "GET", "/api/agent/jobs/pending")
    assert pending.status_code == 200
    assert pending.json()[0]["job_id"] == created["job_id"]
    denied = signed(
        client, "POST", f"/api/agent/jobs/{created['job_id']}/lease", {"local_approved": False}
    )
    assert denied.status_code == 403
    leased = signed(
        client, "POST", f"/api/agent/jobs/{created['job_id']}/lease", {"local_approved": True}
    )
    assert leased.status_code == 200
    finished = signed(
        client,
        "POST",
        f"/api/agent/jobs/{created['job_id']}/result",
        {"succeeded": True, "result": {"objects": 2}, "error": ""},
    )
    assert finished.status_code == 200
    assert finished.json()["state"] == "succeeded"


def test_read_job_is_approved_without_local_confirmation(client: TestClient):
    csrf = login(client)
    created = client.post(
        "/api/jobs",
        headers={"X-CSRF-Token": csrf},
        json={"operation": "dashboard.snapshot", "payload": {}},
    ).json()
    assert created["state"] == "approved"
    leased = signed(
        client, "POST", f"/api/agent/jobs/{created['job_id']}/lease", {"local_approved": False}
    )
    assert leased.status_code == 200


def test_agent_signature_replay_is_rejected(client: TestClient):
    login(client)
    nonce = secrets.token_urlsafe(24)
    first = signed(client, "GET", "/api/agent/jobs/pending", nonce=nonce)
    second = signed(client, "GET", "/api/agent/jobs/pending", nonce=nonce)
    assert first.status_code == 200
    assert second.status_code == 409


def test_critical_job_requires_different_admin(client: TestClient):
    csrf = login(client)
    created = client.post(
        "/api/jobs",
        headers={"X-CSRF-Token": csrf},
        json={"operation": "maintenance.execute", "payload": {"action": "compact", "parameters": {}}},
    ).json()
    response = client.post(
        f"/api/jobs/{created['job_id']}/approve", headers={"X-CSRF-Token": csrf}, json={}
    )
    assert response.status_code == 409


def test_unknown_operation_and_cross_origin_are_blocked(client: TestClient):
    csrf = login(client)
    unknown = client.post(
        "/api/jobs", headers={"X-CSRF-Token": csrf}, json={"operation": "shell.execute", "payload": {}}
    )
    assert unknown.status_code == 400
    cross_origin = client.post(
        "/api/jobs",
        headers={"X-CSRF-Token": csrf, "Origin": "https://attacker.example"},
        json={"operation": "dashboard.snapshot", "payload": {}},
    )
    assert cross_origin.status_code == 403


def test_contributor_has_no_operational_job_access(client: TestClient):
    csrf = login(client)
    created = client.post(
        "/api/users",
        headers={"X-CSRF-Token": csrf},
        json={
            "email": "contributor@example.test",
            "display_name": "Contributor",
            "role": "contributor",
            "password": "contributor-secure-password",
        },
    )
    assert created.status_code == 200
    client.post("/api/auth/logout", headers={"X-CSRF-Token": csrf}, json={})
    login(client, "contributor@example.test", "contributor-secure-password")
    assert client.get("/api/catalog").json() == []
    assert client.get("/api/jobs").status_code == 403


def test_disabled_user_session_is_revoked(client: TestClient):
    csrf = login(client)
    created = client.post(
        "/api/users",
        headers={"X-CSRF-Token": csrf},
        json={
            "email": "viewer@example.test",
            "display_name": "Viewer",
            "role": "viewer",
            "password": "viewer-secure-password",
        },
    ).json()
    client.post("/api/auth/logout", headers={"X-CSRF-Token": csrf}, json={})
    login(client, "viewer@example.test", "viewer-secure-password")
    assert client.get("/api/auth/me").status_code == 200
    admin_client = TestClient(client.app)
    admin_csrf = login(admin_client)
    response = admin_client.post(
        f"/api/users/{created['user_id']}/disable", headers={"X-CSRF-Token": admin_csrf}, json={}
    )
    assert response.status_code == 200
    assert client.get("/api/auth/me").status_code == 401
