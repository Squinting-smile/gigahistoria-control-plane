"""Per-machine startup preferences kept outside every business database."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any


CONFIG_SCHEMA = "gigahistoria.instance_config"
CONFIG_VERSION = 2
REVIEW_TABLE_KEYS = ("review_queue", "review_batch", "model_run")


def instance_config_path() -> Path:
    override = os.environ.get("GIGAHISTORIA_INSTANCE_CONFIG", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    base = Path(local_app_data) if local_app_data else Path.home() / "AppData" / "Local"
    return base / "Gigahistoria" / "instance.json"


def read_instance_config() -> dict[str, Any]:
    path = instance_config_path()
    if not path.is_file():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def preferred_database_home() -> str:
    return str(read_instance_config().get("database_home") or "").strip()


def preferred_feishu_mode() -> str:
    value = str(read_instance_config().get("feishu_mode") or "lark_cli").strip()
    return value if value in {"disabled", "lark_cli"} else "lark_cli"


def preferred_feishu_config_path() -> str:
    return str(read_instance_config().get("feishu_config_path") or "").strip()


def inspect_database_home(value: str) -> dict[str, Any]:
    text = value.strip()
    if not text:
        return {
            "path": "",
            "valid": False,
            "errors": ["数据库根目录不能为空"],
            "warnings": [],
        }
    path = Path(text).expanduser().resolve()
    errors: list[str] = []
    warnings: list[str] = []
    if not path.exists():
        errors.append("目录不存在")
    elif not path.is_dir():
        errors.append("路径不是目录")
    else:
        required = (".gigahistoria", "raw")
        missing = [name for name in required if not (path / name).is_dir()]
        if missing:
            errors.append("缺少数据库目录: " + "、".join(missing))
        if not os.access(path, os.R_OK):
            errors.append("当前用户不可读取该目录")
        if not os.access(path, os.W_OK):
            errors.append("当前用户不可写入该目录")
        if path.drive.startswith("\\") or str(path).startswith("\\"):
            warnings.append("网络共享目录需要额外验证 SQLite 锁与断线恢复，正式使用建议本地磁盘")
    free_bytes = 0
    if path.exists():
        try:
            free_bytes = shutil.disk_usage(path).free
        except OSError:
            warnings.append("无法读取磁盘剩余空间")
    control_db = path / ".gigahistoria" / "control.db"
    if path.is_dir() and not control_db.is_file():
        warnings.append("尚无 control.db；首次启动将创建控制库")
    return {
        "path": str(path),
        "valid": not errors,
        "errors": errors,
        "warnings": warnings,
        "control_db": str(control_db),
        "control_db_exists": control_db.is_file(),
        "control_db_bytes": control_db.stat().st_size if control_db.is_file() else 0,
        "free_bytes": free_bytes,
    }


def inspect_feishu_config(value: str, mode: str) -> dict[str, Any]:
    if mode == "disabled":
        return {
            "mode": mode,
            "path": "",
            "valid": True,
            "errors": [],
            "warnings": ["离线试用模式不会推送、拉取或压缩飞书审核工作台"],
            "review_base_configured": False,
            "configured_tables": [],
        }
    text = value.strip()
    errors: list[str] = []
    warnings: list[str] = []
    if not text:
        errors.append("lark-cli 模式必须指定飞书表映射 JSON")
        path = Path()
        payload: dict[str, Any] = {}
    else:
        path = Path(text).expanduser().resolve()
        try:
            loaded = json.loads(path.read_text(encoding="utf-8-sig"))
            payload = loaded if isinstance(loaded, dict) else {}
            if not isinstance(loaded, dict):
                errors.append("飞书映射文件顶层必须是 JSON 对象")
        except FileNotFoundError:
            payload = {}
            errors.append("飞书映射文件不存在")
        except (OSError, json.JSONDecodeError) as exc:
            payload = {}
            errors.append(f"飞书映射文件无法读取: {exc}")
    review_token = str(payload.get("review_base_token") or "").strip()
    if not review_token:
        errors.append("缺少 review_base_token")
    tables = payload.get("review_tables")
    table_map = tables if isinstance(tables, dict) else {}
    configured = [key for key in REVIEW_TABLE_KEYS if str(table_map.get(key) or "").strip()]
    missing = [key for key in REVIEW_TABLE_KEYS if key not in configured]
    if missing:
        errors.append("缺少审核表映射: " + "、".join(missing))
    if payload.get("data_base_token"):
        warnings.append("data_base_token 当前不会用于业务数据镜像；试用版只需要审核工作台")
    return {
        "mode": mode,
        "path": str(path) if text else "",
        "valid": not errors,
        "errors": errors,
        "warnings": warnings,
        "review_base_configured": bool(review_token),
        "configured_tables": configured,
    }


def preview_instance_config(
    database_home: str,
    feishu_mode: str,
    feishu_config_path: str,
) -> dict[str, Any]:
    if feishu_mode not in {"disabled", "lark_cli"}:
        raise ValueError("飞书模式必须是 disabled 或 lark_cli")
    database = inspect_database_home(database_home)
    feishu = inspect_feishu_config(feishu_config_path, feishu_mode)
    errors = [*database["errors"], *feishu["errors"]]
    return {
        "can_execute": not errors,
        "changed": 1,
        "restart_required": True,
        "database": database,
        "feishu": feishu,
        "errors": errors,
        "warnings": [*database["warnings"], *feishu["warnings"]],
    }


def preview_database_config(database_home: str) -> dict[str, Any]:
    database = inspect_database_home(database_home)
    return {
        "can_execute": database["valid"],
        "changed": 1,
        "restart_required": True,
        "database": database,
        "errors": list(database["errors"]),
        "warnings": list(database["warnings"]),
    }


def save_database_config(database_home: str) -> dict[str, Any]:
    preview = preview_database_config(database_home)
    if not preview["can_execute"]:
        raise ValueError("数据库位置未通过预检")
    path = instance_config_path()
    current = read_instance_config()
    selected_path = preview["database"]["path"]
    recent = [
        str(item).strip()
        for item in current.get("recent_databases", [])
        if str(item).strip() and str(item).strip() != selected_path
    ]
    payload = {
        **current,
        "schema": CONFIG_SCHEMA,
        "schema_version": CONFIG_VERSION,
        "database_home": selected_path,
        "recent_databases": [selected_path, *recent][:10],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temp.replace(path)
    return {
        "saved": True,
        "config_path": str(path),
        "restart_required": True,
        "next_start": payload,
    }


def save_instance_config(
    database_home: str,
    feishu_mode: str,
    feishu_config_path: str,
) -> dict[str, Any]:
    preview = preview_instance_config(database_home, feishu_mode, feishu_config_path)
    if not preview["can_execute"]:
        raise ValueError("实例配置未通过预检")
    path = instance_config_path()
    current = read_instance_config()
    recent = [
        str(item).strip()
        for item in current.get("recent_databases", [])
        if str(item).strip() and str(item).strip() != preview["database"]["path"]
    ]
    payload = {
        "schema": CONFIG_SCHEMA,
        "schema_version": CONFIG_VERSION,
        "database_home": preview["database"]["path"],
        "feishu_mode": feishu_mode,
        "feishu_config_path": preview["feishu"]["path"] if feishu_mode == "lark_cli" else "",
        "recent_databases": [preview["database"]["path"], *recent][:10],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)
    return {
        "saved": True,
        "config_path": str(path),
        "restart_required": True,
        "next_start": payload,
    }
