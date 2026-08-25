"""Read-only discovery and local configuration of a Feishu review Base."""

from __future__ import annotations

import re
from typing import Any

from instance_config import save_instance_config
from settings import (
    CONTROL_ROOT,
    EXPECTED_FIELD_NAMES,
    EXPECTED_FIELD_TYPES,
    TableSpec,
    VAULT_ROOT,
)
from review_platform import ReviewPlatformClient, create_review_client
from vault_io import atomic_write_json


MAPPING_PATH = CONTROL_ROOT / "config" / "feishu_tables.json"
TABLE_DEFINITIONS = {
    "review_queue": ("13_review", "review_queue", "queue_id", ("reviewqueue", "审核队列")),
    "review_batch": ("13_review", "review_batch", "batch_id", ("reviewbatch", "审核批次")),
    "model_run": ("15_model_run", "model_run", "run_id", ("modelrun", "模型运行")),
}


def _matches_table(name: str, aliases: tuple[str, ...]) -> bool:
    compact = re.sub(r"[^a-z0-9]", "", name.lower())
    return any(alias in name or alias in compact for alias in aliases)


def discover_review_base(
    base_url: str, client: ReviewPlatformClient | None = None
) -> dict[str, Any]:
    base_url = base_url.strip()
    if not re.match(r"^https://[^/]+/(?:base|wiki)/", base_url):
        raise ValueError("请输入完整的飞书 Base 或 Wiki HTTPS 链接")
    client = client or create_review_client(readonly_setup=True)
    resolved = client.run(
        ["base", "+url-resolve", "--url", base_url, "--as", "user", "--format", "json"]
    ).get("data", {})
    base_token = str(resolved.get("base_token") or "")
    if not base_token or resolved.get("resource_type") != "bitable":
        raise ValueError("链接未解析到飞书多维表格")
    listed = client.run(
        [
            "base", "+table-list", "--base-token", base_token,
            "--limit", "100", "--as", "user", "--format", "json",
        ]
    )
    tables = listed.get("data", {}).get("tables", [])
    mapping: dict[str, str] = {}
    discovered: list[dict[str, Any]] = []
    errors: list[str] = []
    for key, (directory, record_type, id_field, aliases) in TABLE_DEFINITIONS.items():
        matches = [row for row in tables if _matches_table(str(row.get("name") or ""), aliases)]
        if len(matches) != 1:
            errors.append(
                f"{key} {'未找到' if not matches else '匹配到多张表'}，请确保表名包含标准英文名或中文名"
            )
            continue
        row = matches[0]
        table_id = str(row.get("id") or "")
        mapping[key] = table_id
        spec = TableSpec(directory, table_id, record_type, id_field, base_token)
        live = client.fields(spec)
        expected = EXPECTED_FIELD_NAMES[record_type]
        missing = sorted(expected - set(live))
        extra = sorted(set(live) - expected)
        mismatches = sorted(
            name
            for name in expected & set(live)
            if live[name].field_type != EXPECTED_FIELD_TYPES[record_type][name]
        )
        valid = not missing and not extra and not mismatches
        if not valid:
            errors.append(f"{key} 字段合同不一致")
        discovered.append(
            {
                "key": key,
                "name": str(row.get("name") or ""),
                "table_id": table_id,
                "records": int(row.get("records_count") or 0),
                "valid": valid,
                "field_count": len(live),
                "missing": missing,
                "extra": extra,
                "type_mismatches": mismatches,
            }
        )
    return {
        "can_execute": not errors and len(mapping) == 3,
        "changed": 1,
        "base_title": str(resolved.get("title") or ""),
        "base_token": base_token,
        "tables": discovered,
        "mapping": mapping,
        "errors": errors,
        "restart_required": True,
    }


def configure_review_base(base_url: str) -> dict[str, Any]:
    result = discover_review_base(base_url)
    if not result["can_execute"]:
        raise ValueError("飞书审核工作台未通过字段合同检查")
    payload = {
        "review_base_token": result["base_token"],
        "review_tables": result["mapping"],
    }
    previous = MAPPING_PATH.read_bytes() if MAPPING_PATH.is_file() else None
    atomic_write_json(MAPPING_PATH, payload)
    try:
        save_instance_config(str(VAULT_ROOT), "lark_cli", str(MAPPING_PATH))
    except Exception:
        if previous is None:
            MAPPING_PATH.unlink(missing_ok=True)
        else:
            temp = MAPPING_PATH.with_suffix(MAPPING_PATH.suffix + ".rollback.tmp")
            temp.write_bytes(previous)
            temp.replace(MAPPING_PATH)
        raise
    return {
        "configured": True,
        "mapping_path": str(MAPPING_PATH),
        "base_title": result["base_title"],
        "restart_required": True,
    }
