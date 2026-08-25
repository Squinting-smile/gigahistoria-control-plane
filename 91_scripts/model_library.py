#!/usr/bin/env python3
"""Shared model connections and per-workflow role bindings."""

from __future__ import annotations

import json
import os
import secrets
from typing import Any
from urllib.parse import urlparse

from settings import CONTROL_ROOT
from vault_io import atomic_write_json
from credential_store import CredentialStoreError, delete_secret, get_secret, model_secret_key, set_secret


LIBRARY_PATH = CONTROL_ROOT / "config" / "model_library.json"
LEGACY_PATH = CONTROL_ROOT / "config" / "element_models.json"
WORKFLOWS = ("element", "corpus", "relation")
SLOTS = ("model1", "model2")
PROVIDERS = {"openai", "deepseek", "zhipu", "moonshot", "other"}
OFFICIAL_HOSTS = {
    "api.openai.com": "openai",
    "api.deepseek.com": "deepseek",
    "open.bigmodel.cn": "zhipu",
    "api.moonshot.cn": "moonshot",
}
_SESSION_KEYS: dict[str, str] = {}


class ModelLibraryError(RuntimeError):
    pass


def _empty() -> dict[str, Any]:
    return {
        "schema": "gigahistoria.model_library",
        "schema_version": 1,
        "profiles": [],
        "bindings": {
            workflow: {slot: "" for slot in SLOTS} for workflow in WORKFLOWS
        },
    }


def _validate_endpoint(value: str) -> str:
    value = value.strip().rstrip("/")
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ModelLibraryError("API 地址必须是完整的 http(s) URL")
    if parsed.scheme == "http" and parsed.hostname not in {
        "127.0.0.1", "localhost", "::1"
    }:
        raise ModelLibraryError("公网模型 API 必须使用 HTTPS；HTTP 仅允许本机地址")
    if parsed.username or parsed.password:
        raise ModelLibraryError("API 地址不能包含用户名或密码")
    return value


def _normalized_profile(row: dict[str, Any], profile_id: str) -> dict[str, Any]:
    provider = str(row.get("provider", "other")).strip() or "other"
    if provider not in PROVIDERS:
        raise ModelLibraryError(f"不支持的模型提供方：{provider}")
    name = str(row.get("name", "")).strip()
    model = str(row.get("model", "")).strip()
    if not name:
        raise ModelLibraryError("模型库名称不能为空")
    if not model:
        raise ModelLibraryError("API 模型 ID 不能为空")
    timeout = int(row.get("timeout_seconds", 90))
    if not 10 <= timeout <= 600:
        raise ModelLibraryError("模型超时必须在 10 至 600 秒之间")
    base_url = _validate_endpoint(str(row.get("base_url", "")))
    host = (urlparse(base_url).hostname or "").lower()
    official_provider = OFFICIAL_HOSTS.get(host)
    if official_provider and provider not in {official_provider, "other"}:
        raise ModelLibraryError(
            f"提供方 {provider} 与官方 API 地址 {host} 不匹配"
        )
    return {
        "profile_id": profile_id,
        "name": name,
        "provider": provider,
        "base_url": base_url,
        "model": model,
        "api_key_env": str(row.get("api_key_env", "")).strip(),
        "timeout_seconds": timeout,
    }


def _migrate_legacy() -> dict[str, Any] | None:
    if not LEGACY_PATH.exists():
        return None
    try:
        legacy = json.loads(LEGACY_PATH.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return None
    state = _empty()
    for slot in SLOTS:
        row = legacy.get(slot)
        if not isinstance(row, dict) or not str(row.get("model", "")).strip():
            continue
        profile_id = f"mdl_legacy_{slot}"
        profile = _normalized_profile(
            {**row, "name": f"旧配置 {slot.upper()}"}, profile_id
        )
        state["profiles"].append(profile)
        for workflow in WORKFLOWS:
            state["bindings"][workflow][slot] = profile_id
    return state if state["profiles"] else None


def _migrate_legacy_secrets(state: dict[str, Any]) -> None:
    """Copy unambiguous legacy slot secrets to their bound library profiles."""
    for slot in SLOTS:
        profile_ids = {
            str(binding.get(slot, ""))
            for binding in state["bindings"].values()
            if str(binding.get(slot, ""))
        }
        if len(profile_ids) != 1:
            continue
        profile_id = next(iter(profile_ids))
        current_key = model_secret_key(profile_id)
        legacy_key = model_secret_key(f"legacy_{slot}")
        try:
            if not get_secret(current_key):
                legacy_secret = get_secret(legacy_key)
                if legacy_secret:
                    set_secret(current_key, legacy_secret)
        except CredentialStoreError:
            continue


def _load() -> dict[str, Any]:
    if LIBRARY_PATH.exists():
        try:
            raw = json.loads(LIBRARY_PATH.read_text(encoding="utf-8-sig"))
        except json.JSONDecodeError as exc:
            raise ModelLibraryError("模型库配置不是有效 JSON") from exc
        state = _empty()
        if isinstance(raw.get("profiles"), list):
            state["profiles"] = raw["profiles"]
        if isinstance(raw.get("bindings"), dict):
            for workflow in WORKFLOWS:
                incoming = raw["bindings"].get(workflow, {})
                if isinstance(incoming, dict):
                    state["bindings"][workflow].update(
                        {slot: str(incoming.get(slot, "")) for slot in SLOTS}
                    )
        _migrate_legacy_secrets(state)
        return state
    migrated = _migrate_legacy()
    if migrated:
        atomic_write_json(LIBRARY_PATH, migrated)
        _migrate_legacy_secrets(migrated)
        return migrated
    return _empty()


def _save(state: dict[str, Any]) -> None:
    atomic_write_json(LIBRARY_PATH, state)


def _key_source(profile: dict[str, Any]) -> str:
    profile_id = str(profile["profile_id"])
    env_name = str(profile.get("api_key_env", "")).strip()
    if _SESSION_KEYS.get(profile_id):
        return "session"
    try:
        if get_secret(model_secret_key(profile_id)):
            return "windows_user"
    except CredentialStoreError:
        pass
    if env_name and os.environ.get(env_name):
        return "environment"
    return ""


def _public(profile: dict[str, Any]) -> dict[str, Any]:
    source = _key_source(profile)
    return {**profile, "key_configured": bool(source), "key_source": source}


def library_state() -> dict[str, Any]:
    state = _load()
    return {
        "profiles": [_public(row) for row in state["profiles"]],
        "bindings": state["bindings"],
        "workflows": list(WORKFLOWS),
    }


def create_profile(row: dict[str, Any]) -> dict[str, Any]:
    state = _load()
    existing = {str(item.get("profile_id", "")) for item in state["profiles"]}
    profile_id = "mdl_" + secrets.token_hex(6)
    while profile_id in existing:
        profile_id = "mdl_" + secrets.token_hex(6)
    profile = _normalized_profile(row, profile_id)
    state["profiles"].append(profile)
    key = str(row.get("api_key", "")).strip()
    if key:
        try:
            set_secret(model_secret_key(profile_id), key)
        except CredentialStoreError:
            _SESSION_KEYS[profile_id] = key
    _save(state)
    return _public(profile)


def update_profile(profile_id: str, row: dict[str, Any]) -> dict[str, Any]:
    state = _load()
    for index, current in enumerate(state["profiles"]):
        if current.get("profile_id") == profile_id:
            profile = _normalized_profile(row, profile_id)
            state["profiles"][index] = profile
            key = str(row.get("api_key", "")).strip()
            if key:
                try:
                    set_secret(model_secret_key(profile_id), key)
                    _SESSION_KEYS.pop(profile_id, None)
                except CredentialStoreError:
                    _SESSION_KEYS[profile_id] = key
            _save(state)
            return _public(profile)
    raise ModelLibraryError("模型库条目不存在")


def delete_profile(profile_id: str) -> None:
    state = _load()
    uses = [
        f"{workflow}.{slot}"
        for workflow, slots in state["bindings"].items()
        for slot, selected in slots.items()
        if selected == profile_id
    ]
    if uses:
        raise ModelLibraryError("模型仍被工作流使用：" + "、".join(uses))
    remaining = [
        row for row in state["profiles"] if row.get("profile_id") != profile_id
    ]
    if len(remaining) == len(state["profiles"]):
        raise ModelLibraryError("模型库条目不存在")
    state["profiles"] = remaining
    _SESSION_KEYS.pop(profile_id, None)
    try:
        delete_secret(model_secret_key(profile_id))
    except CredentialStoreError:
        pass
    _save(state)


def save_binding(workflow: str, binding: dict[str, Any]) -> dict[str, Any]:
    if workflow not in WORKFLOWS:
        raise ModelLibraryError("未知工作流")
    if set(binding) != set(SLOTS):
        raise ModelLibraryError("必须同时选择模型1和模型2")
    state = _load()
    available = {str(row.get("profile_id", "")) for row in state["profiles"]}
    selected = {slot: str(binding.get(slot, "")).strip() for slot in SLOTS}
    missing = [profile_id for profile_id in selected.values() if profile_id not in available]
    if missing:
        raise ModelLibraryError("绑定包含不存在的模型库条目")
    state["bindings"][workflow] = selected
    _save(state)
    return workflow_configuration(workflow)


def profile_configuration(profile_id: str) -> dict[str, Any]:
    for row in _load()["profiles"]:
        if row.get("profile_id") == profile_id:
            return dict(row)
    raise ModelLibraryError("模型库条目不存在")


def workflow_configuration(workflow: str) -> dict[str, Any]:
    if workflow not in WORKFLOWS:
        raise ModelLibraryError("未知工作流")
    state = _load()
    profiles = {str(row.get("profile_id", "")): row for row in state["profiles"]}
    models = []
    for slot in SLOTS:
        profile_id = state["bindings"][workflow].get(slot, "")
        profile = profiles.get(profile_id)
        if profile:
            models.append({"slot": slot, **_public(profile)})
        else:
            models.append({
                "slot": slot, "profile_id": "", "name": "", "provider": "other",
                "base_url": "", "model": "", "api_key_env": "",
                "timeout_seconds": 90, "key_configured": False, "key_source": "",
            })
    return {"workflow": workflow, "binding": state["bindings"][workflow], "models": models}


def api_key(profile_id: str, profile: dict[str, Any]) -> str:
    key = _SESSION_KEYS.get(profile_id, "")
    if not key:
        try:
            key = get_secret(model_secret_key(profile_id))
        except CredentialStoreError as exc:
            raise ModelLibraryError(str(exc)) from exc
    if not key:
        env_name = str(profile.get("api_key_env", "")).strip()
        key = os.environ.get(env_name, "") if env_name else ""
    if not key:
        raise ModelLibraryError(f"模型 {profile.get('name') or profile_id} 尚未配置 API 密钥")
    return key
