"""Read-only instance diagnostics and next-start configuration management."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

from instance_config import (
    inspect_database_home,
    inspect_feishu_config,
    instance_config_path,
    preview_database_config,
    preview_instance_config,
    read_instance_config,
    save_database_config,
    save_instance_config,
)
from settings import APP_VERSION, CONTROL_ROOT, FEISHU_CONFIG_PATH, FEISHU_MODE, VAULT_ROOT


REQUIRED_LARK_SCOPES = {
    "base:field:read",
    "base:record:create",
    "base:record:delete",
    "base:record:read",
    "base:record:update",
    "base:table:read",
    "contact:user:search",
}


def _lark_cli_status() -> dict[str, Any]:
    executable = shutil.which("lark-cli.cmd") or shutil.which("lark-cli")
    if not executable:
        return {
            "installed": False,
            "authenticated": False,
            "identity": "",
            "user_name": "",
            "status": "not_installed",
            "missing_scopes": sorted(REQUIRED_LARK_SCOPES),
        }
    try:
        result = subprocess.run(
            [executable, "auth", "status", "--json"],
            cwd=VAULT_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
        )
        payload = json.loads(result.stdout) if result.returncode == 0 else {}
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
        payload = {}
    identities = payload.get("identities") if isinstance(payload, dict) else {}
    identities = identities if isinstance(identities, dict) else {}
    selected_name = str(payload.get("identity") or "user") if isinstance(payload, dict) else "user"
    selected = identities.get(selected_name)
    selected = selected if isinstance(selected, dict) else {}
    user = identities.get("user")
    user = user if isinstance(user, dict) else {}
    scopes = set(str(user.get("scope") or "").split())
    available = bool(selected.get("available"))
    status = str(selected.get("status") or "unknown")
    return {
        "installed": True,
        "authenticated": available and status in {"ready", "needs_refresh"},
        "identity": selected_name,
        "user_name": str(user.get("userName") or ""),
        "status": status,
        "missing_scopes": sorted(REQUIRED_LARK_SCOPES - scopes),
    }


def system_configuration() -> dict[str, Any]:
    saved = read_instance_config()
    current_db = VAULT_ROOT / ".gigahistoria" / "control.db"
    active_config = str(FEISHU_CONFIG_PATH.resolve())
    return {
        "app_version": APP_VERSION,
        "instance_config_path": str(instance_config_path()),
        "current": {
            "database_home": str(VAULT_ROOT),
            "control_db": str(current_db),
            "control_db_exists": current_db.is_file(),
            "control_db_bytes": current_db.stat().st_size if current_db.is_file() else 0,
            "database_writable": os.access(VAULT_ROOT, os.W_OK),
            "database_check": inspect_database_home(str(VAULT_ROOT)),
            "feishu_mode": FEISHU_MODE,
            "feishu_config_path": active_config,
            "feishu_check": inspect_feishu_config(active_config, FEISHU_MODE),
        },
        "next_start": {
            "database_home": str(saved.get("database_home") or VAULT_ROOT),
            "feishu_mode": str(saved.get("feishu_mode") or FEISHU_MODE),
            "feishu_config_path": str(saved.get("feishu_config_path") or active_config),
            "configured": bool(saved),
            "recent_databases": list(saved.get("recent_databases") or []),
        },
        "recommended_backup_root": str(VAULT_ROOT.parent / "Gigahistoria Backups"),
        "lark_cli": _lark_cli_status(),
        "principles": {
            "database_switch_requires_restart": True,
            "business_data_local_only": True,
            "feishu_review_only": True,
            "secrets_stored_by_platform": True,
        },
    }


def runtime_capabilities(actor_role: str = "") -> dict[str, Any]:
    """Return effective capabilities for API enforcement and UI presentation."""
    feishu_check = inspect_feishu_config(str(FEISHU_CONFIG_PATH.resolve()), FEISHU_MODE)
    lark = _lark_cli_status() if FEISHU_MODE == "lark_cli" else {
        "installed": False,
        "authenticated": False,
        "status": "disabled",
        "missing_scopes": sorted(REQUIRED_LARK_SCOPES),
    }
    reasons: list[str] = []
    if FEISHU_MODE != "lark_cli":
        reasons.append("当前实例为离线模式")
    if not feishu_check.get("valid"):
        reasons.extend(str(item) for item in feishu_check.get("errors", []))
    if FEISHU_MODE == "lark_cli" and not lark.get("installed"):
        reasons.append("未安装 lark-cli")
    elif FEISHU_MODE == "lark_cli" and not lark.get("authenticated"):
        reasons.append("lark-cli 尚未完成授权或授权已失效")
    missing_scopes = set(lark.get("missing_scopes") or [])
    review_missing_scopes = missing_scopes - {"contact:user:search"}
    if FEISHU_MODE == "lark_cli" and review_missing_scopes:
        reasons.append(f"飞书审核授权缺少 {len(review_missing_scopes)} 项权限")
    feishu_available = not reasons
    return {
        "actor_role": actor_role,
        "feishu_mode": FEISHU_MODE,
        "feishu_available": feishu_available,
        "feishu_reasons": reasons,
        "review_remote_actions": feishu_available,
        "reviewer_search": feishu_available and "contact:user:search" not in missing_scopes,
        "reviewer_search_reason": (
            "" if "contact:user:search" not in missing_scopes
            else "飞书授权缺少 contact:user:search"
        ),
        "review_local_actions": True,
        "model_calls": True,
        "source_uploads": True,
    }


__all__ = [
    "preview_database_config",
    "preview_instance_config",
    "save_database_config",
    "save_instance_config",
    "system_configuration",
    "runtime_capabilities",
]
