"""Per-database Feishu reviewer directory."""

from __future__ import annotations

import json
import re
from typing import Any

from settings import CONTROL_ROOT
from review_platform import create_review_client
from vault_io import atomic_write_json


DIRECTORY_PATH = CONTROL_ROOT / "config" / "reviewers.json"


def _load() -> dict[str, Any]:
    if not DIRECTORY_PATH.is_file():
        return {"schema": "gigahistoria.reviewers", "schema_version": 1, "reviewers": []}
    try:
        payload = json.loads(DIRECTORY_PATH.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        raise ValueError("审核人目录不是有效 JSON")
    if not isinstance(payload, dict) or not isinstance(payload.get("reviewers"), list):
        raise ValueError("审核人目录结构无效")
    return payload


def list_reviewers(include_disabled: bool = False) -> list[dict[str, str]]:
    rows = [dict(row) for row in _load()["reviewers"] if isinstance(row, dict)]
    if not include_disabled:
        rows = [row for row in rows if row.get("status", "active") == "active"]
    return sorted(rows, key=lambda row: str(row.get("name", "")).casefold())


def search_feishu_reviewers(query: str) -> list[dict[str, str]]:
    query = query.strip()
    if not query or len(query) > 50:
        raise ValueError("请输入 1 至 50 个字符的姓名或关键词")
    payload = create_review_client().run(
        [
            "contact", "+search-user", "--query", query,
            "--exclude-external-users", "--page-size", "20", "--as", "user",
        ]
    )
    users = payload.get("data", {}).get("users", [])
    return [
        {
            "name": str(row.get("localized_name") or row.get("name") or row.get("open_id")),
            "open_id": str(row.get("open_id") or ""),
        }
        for row in users
        if isinstance(row, dict) and str(row.get("open_id") or "").startswith("ou_")
        and row.get("is_activated", True)
    ]


def resolve_feishu_reviewer(open_id: str) -> dict[str, str]:
    if not re.fullmatch(r"ou_[A-Za-z0-9_-]+", open_id.strip()):
        raise ValueError("审核人 open_id 格式无效")
    payload = create_review_client().run(
        [
            "contact", "+search-user", "--user-ids", open_id.strip(),
            "--exclude-external-users", "--as", "user",
        ]
    )
    users = payload.get("data", {}).get("users", [])
    row = next(
        (
            item for item in users
            if isinstance(item, dict)
            and item.get("open_id") == open_id.strip()
            and item.get("is_activated", True)
        ),
        None,
    )
    if not row:
        raise ValueError("审核人不存在、未激活或不属于当前可访问租户")
    return {
        "name": str(row.get("localized_name") or row.get("name") or open_id),
        "open_id": open_id.strip(),
    }


def save_reviewer(name: str, open_id: str) -> dict[str, str]:
    name = name.strip()
    open_id = open_id.strip()
    if not name or len(name) > 80:
        raise ValueError("审核人名称不能为空且不能超过 80 个字符")
    if not re.fullmatch(r"ou_[A-Za-z0-9_-]+", open_id):
        raise ValueError("审核人 open_id 格式无效")
    payload = _load()
    rows = payload["reviewers"]
    existing = next((row for row in rows if row.get("open_id") == open_id), None)
    if existing:
        existing.update({"name": name, "status": "active"})
        result = existing
    else:
        result = {"name": name, "open_id": open_id, "status": "active"}
        rows.append(result)
    atomic_write_json(DIRECTORY_PATH, payload)
    return dict(result)


def disable_reviewer(open_id: str) -> bool:
    payload = _load()
    for row in payload["reviewers"]:
        if row.get("open_id") == open_id:
            row["status"] = "disabled"
            atomic_write_json(DIRECTORY_PATH, payload)
            return True
    return False
