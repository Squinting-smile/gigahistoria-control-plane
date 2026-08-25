"""Persistent source metadata used by batch ingestion and downstream IDs."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from settings import CONTROL_ROOT, SOURCE_PROFILES
from vault_io import atomic_write_json

CATALOG_PATH = CONTROL_ROOT / "config" / "source_profiles.json"

BUILTIN_METADATA: dict[str, dict[str, Any]] = {
    "史记": {"author": "司马迁", "period": "西汉", "genre": "jizhuanti", "responsibility": "zhuan"},
    "汉书": {"author": "班固", "period": "东汉", "genre": "jizhuanti", "responsibility": "zhuan"},
    "史记集解": {"author": "裴骃", "period": "刘宋", "genre": "other", "responsibility": "zhu"},
    "史记索隐": {"author": "司马贞", "period": "唐", "genre": "other", "responsibility": "zhu"},
    "史记正义": {"author": "张守节", "period": "唐", "genre": "other", "responsibility": "shu"},
    "资治通鉴": {"author": "司马光", "period": "北宋", "genre": "biannian", "responsibility": "bian"},
}

REQUIRED_FIELDS = (
    "author", "period", "classification", "genre", "responsibility",
)
CLASSIFICATIONS = {
    "A_正史", "B_权威注疏考据", "C_通鉴史论", "D_文学演绎", "U_待分类",
}
GENRES = {"jizhuanti", "biannian", "yeshi", "other"}
RESPONSIBILITIES = {"zhuan", "zhu", "shu", "jiao", "bian", "ji", "ke"}


def _user_entries() -> dict[str, dict[str, Any]]:
    if not CATALOG_PATH.is_file():
        return {}
    try:
        payload = json.loads(CATALOG_PATH.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return {}
    entries = payload.get("sources", {}) if isinstance(payload, dict) else {}
    return entries if isinstance(entries, dict) else {}


def _stable_profile(title: str) -> dict[str, str]:
    builtin = SOURCE_PROFILES.get(title)
    if builtin:
        return dict(builtin)
    digest = hashlib.sha256(title.encode("utf-8")).hexdigest()[:10]
    return {
        "source_key": f"SRC_USER_{digest.upper()}",
        "subdir": f"src_user_{digest}",
        "dynasty": "UNK",
        "classification": "U_待分类",
        "independence_group": title,
    }


def get_source_entry(title: str) -> dict[str, Any] | None:
    title = title.strip()
    user = _user_entries().get(title)
    if user:
        return {**_stable_profile(title), **user, "title": title, "configured_by": "user"}
    if title in SOURCE_PROFILES and title in BUILTIN_METADATA:
        profile = SOURCE_PROFILES[title]
        metadata = BUILTIN_METADATA[title]
        return {
            **profile,
            **metadata,
            "title": title,
            "edition": "待定",
            "publisher": "待定",
            "publication_year": 0,
            "language": "zh-Hant",
            "license_type": "unknown",
            "access_level": "open",
            "bibliographic_note": "原始语料登记；底本与出版信息待人工书目核验。",
            "configured_by": "builtin",
        }
    return None


def source_profile_for(title: str) -> dict[str, str]:
    entry = get_source_entry(title)
    profile = _stable_profile(title)
    if entry:
        for key in ("source_key", "subdir", "dynasty", "classification", "independence_group"):
            if entry.get(key) not in (None, ""):
                profile[key] = str(entry[key])
    return profile


def missing_fields(title: str) -> list[str]:
    entry = get_source_entry(title)
    if not entry:
        return list(REQUIRED_FIELDS)
    missing = [field for field in REQUIRED_FIELDS if not str(entry.get(field, "")).strip()]
    if entry.get("classification") == "U_待分类" and "classification" not in missing:
        missing.append("classification")
    return missing


def save_source_entry(title: str, values: dict[str, Any]) -> dict[str, Any]:
    title = title.strip()
    if not title or any(char in title for char in '<>:"/\\|?*'):
        raise ValueError("史籍名称为空或包含路径字符")
    existing = get_source_entry(title) or {}
    profile = _stable_profile(title)
    entry = {
        "source_key": str(existing.get("source_key") or profile["source_key"]),
        "subdir": str(existing.get("subdir") or profile["subdir"]),
        "dynasty": str(values.get("dynasty") or existing.get("dynasty") or "UNK").strip(),
        "classification": str(values.get("classification") or existing.get("classification") or "").strip(),
        "independence_group": str(values.get("independence_group") or existing.get("independence_group") or title).strip(),
        "author": str(values.get("author") or "").strip(),
        "period": str(values.get("period") or "").strip(),
        "genre": str(values.get("genre") or "").strip(),
        "responsibility": str(values.get("responsibility") or "").strip(),
        "edition": str(values.get("edition") or "待定").strip(),
        "publisher": str(values.get("publisher") or "待定").strip(),
        "publication_year": int(values.get("publication_year") or 0),
        "language": str(values.get("language") or "zh-Hant").strip(),
        "license_type": str(values.get("license_type") or "unknown").strip(),
        "access_level": str(values.get("access_level") or "open").strip(),
        "bibliographic_note": str(values.get("bibliographic_note") or "书目信息由操作台登记，待后续核验。").strip(),
    }
    absent = [field for field in REQUIRED_FIELDS if not str(entry.get(field, "")).strip()]
    if absent:
        raise ValueError(f"必填书目字段未填写: {', '.join(absent)}")
    if entry["classification"] not in CLASSIFICATIONS:
        raise ValueError("史料分类不在允许范围内")
    if entry["classification"] == "U_待分类":
        raise ValueError("正式登记前必须完成史料分类")
    if entry["genre"] not in GENRES:
        raise ValueError("史籍体例不在允许范围内")
    if entry["responsibility"] not in RESPONSIBILITIES:
        raise ValueError("责任类型不在允许范围内")
    payload = {"schema": "gigahistoria.source_catalog", "schema_version": 1, "sources": _user_entries()}
    payload["sources"][title] = entry
    atomic_write_json(CATALOG_PATH, payload)
    return get_source_entry(title) or entry


def delete_user_source_entry(title: str) -> bool:
    """Delete only a user override; builtin catalog metadata is never removed."""
    entries = _user_entries()
    if title not in entries:
        return False
    del entries[title]
    atomic_write_json(
        CATALOG_PATH,
        {
            "schema": "gigahistoria.source_catalog",
            "schema_version": 1,
            "sources": entries,
        },
    )
    return True
