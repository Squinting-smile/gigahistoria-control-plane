"""Shared configuration for the Gigahistoria v3 pipeline."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import sys
import unicodedata


APPLICATION_ROOT = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)).resolve()


def _vault_root() -> Path:
    configured = os.environ.get("GIGAHISTORIA_HOME", "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    if getattr(sys, "frozen", False):
        raise RuntimeError(
            "便携版必须通过 --home 或 GIGAHISTORIA_HOME 连接既有数据库"
        )
    return Path(__file__).resolve().parents[1]


def resource_path(*parts: str) -> Path:
    return APPLICATION_ROOT.joinpath(*parts)


def _app_version() -> str:
    configured = os.environ.get("GIGAHISTORIA_APP_VERSION", "").strip()
    if configured:
        return configured
    version_path = resource_path("VERSION")
    if version_path.is_file():
        return version_path.read_text(encoding="utf-8").strip() or "dev"
    return "dev"


VAULT_ROOT = _vault_root()
CONTROL_ROOT = VAULT_ROOT / ".gigahistoria"
APP_VERSION = _app_version()
SCHEMA_VERSION = "3.0.0"
CONTENT_VERSION = "1"

TITLE_KEY_TRANSLATION = str.maketrans(
    {
        "项": "項", "纪": "紀", "记": "記", "传": "傳", "书": "書", "礼": "禮",
        "乐": "樂", "历": "歷", "吕": "呂", "齐": "齊", "赵": "趙",
        "韩": "韓", "陈": "陳", "吴": "吳", "刘": "劉", "荆": "荊",
        "卫": "衛", "张": "張", "孙": "孫", "货": "貨", "殖": "殖",
    }
)


def normalize_title_key(value: object) -> str:
    return (
        unicodedata.normalize("NFKC", str(value or ""))
        .translate(TITLE_KEY_TRANSLATION)
        .replace(" ", "")
    )

FEISHU_CONFIG_PATH = Path(
    os.environ.get("GIGAHISTORIA_FEISHU_CONFIG", CONTROL_ROOT / "feishu_tables.json")
)
FEISHU_MODE = os.environ.get("GIGAHISTORIA_FEISHU_MODE", "lark_cli").strip()
if FEISHU_MODE not in {"disabled", "lark_cli"}:
    raise ValueError("GIGAHISTORIA_FEISHU_MODE must be disabled or lark_cli")


def _load_feishu_config() -> dict[str, object]:
    if not FEISHU_CONFIG_PATH.exists():
        return {}
    loaded = json.loads(FEISHU_CONFIG_PATH.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise ValueError(f"Invalid Feishu configuration: {FEISHU_CONFIG_PATH}")
    return loaded


FEISHU_CONFIG = _load_feishu_config()
DATA_BASE_TOKEN = str(FEISHU_CONFIG.get("data_base_token") or "BASE_DATA_NOT_CONFIGURED")
REVIEW_BASE_TOKEN = str(FEISHU_CONFIG.get("review_base_token") or "BASE_REVIEW_NOT_CONFIGURED")


def _feishu_table_id(group: str, name: str) -> str:
    tables = FEISHU_CONFIG.get(group)
    if isinstance(tables, dict) and tables.get(name):
        return str(tables[name])
    return f"TABLE_{name.upper()}_NOT_CONFIGURED"


@dataclass(frozen=True)
class TableSpec:
    directory: str
    table_id: str
    record_type: str
    id_field: str
    base_token: str = DATA_BASE_TOKEN


DATA_TABLES = {
    "00_inbox": TableSpec("00_inbox", _feishu_table_id("data_tables", "00_inbox"), "ingestion_batch", "batch_id"),
    "01_source": TableSpec("01_source", _feishu_table_id("data_tables", "01_source"), "source", "source_id"),
    "02_source_file": TableSpec("02_source_file", _feishu_table_id("data_tables", "02_source_file"), "source_file", "file_id"),
    "03_chapter": TableSpec("03_chapter", _feishu_table_id("data_tables", "03_chapter"), "chapter", "chapter_id"),
    "04_segment": TableSpec("04_segment", _feishu_table_id("data_tables", "04_segment"), "segment", "segment_id"),
    "05_corpus_segment": TableSpec("05_corpus_segment", _feishu_table_id("data_tables", "05_corpus_segment"), "corpus_segment", "corpus_segment_id"),
    "06_element": TableSpec("06_element", _feishu_table_id("data_tables", "06_element"), "element", "element_id"),
    "07_entity": TableSpec("07_entity", _feishu_table_id("data_tables", "07_entity"), "entity", "entity_id"),
    "08_evidence": TableSpec("08_evidence", _feishu_table_id("data_tables", "08_evidence"), "evidence", "evidence_id"),
    "09_confidence_assessment": TableSpec(
        "09_confidence_assessment", _feishu_table_id("data_tables", "09_confidence_assessment"), "confidence_assessment", "assessment_id"
    ),
    "10_relation": TableSpec("10_relation", _feishu_table_id("data_tables", "10_relation"), "relation", "relation_id"),
    "11_term": TableSpec("11_term", _feishu_table_id("data_tables", "11_term"), "term", "term_id"),
    "12_package_manifest": TableSpec(
        "12_package_manifest", _feishu_table_id("data_tables", "12_package_manifest"), "package_manifest", "package_id"
    ),
    "14_external_character": TableSpec(
        "14_external_character", _feishu_table_id("data_tables", "14_external_character"), "external_character", "ext_char_id"
    ),
}

REVIEW_TABLES = {
    "review_queue": TableSpec(
        "13_review", _feishu_table_id("review_tables", "review_queue"), "review_queue", "queue_id", REVIEW_BASE_TOKEN
    ),
    "review_batch": TableSpec(
        "13_review", _feishu_table_id("review_tables", "review_batch"), "review_batch", "batch_id", REVIEW_BASE_TOKEN
    ),
    "model_run": TableSpec(
        "15_model_run", _feishu_table_id("review_tables", "model_run"), "model_run", "run_id", REVIEW_BASE_TOKEN
    ),
}

ALL_TABLES = {**DATA_TABLES, **REVIEW_TABLES}
TABLE_ID_TO_SPEC = {spec.table_id: spec for spec in ALL_TABLES.values()}
TYPE_TO_SPEC = {spec.record_type: spec for spec in ALL_TABLES.values()}

REVIEWABLE_TYPES = {
    "chapter": ("03_chapter", "B1_chapter", "text"),
    "segment": ("04_segment", "B2_segment", "text"),
    "element": ("06_element", "B3_element_draft", "delivery"),
    "corpus_segment": ("05_corpus_segment", "B4_corpus_segment", "delivery"),
    "entity": ("07_entity", "B6_entity", "knowledge_graph"),
    "relation": ("10_relation", "B7_relation", "knowledge_graph"),
    "evidence": ("08_evidence", "B8_evidence", "knowledge_graph"),
    "confidence_assessment": ("09_confidence_assessment", "B9_confidence", "verification"),
    "term": ("11_term", "B10_term", "meta"),
    "package_manifest": ("12_package_manifest", "P1_package_delivery", "delivery"),
}

PIPELINE_STAGES = {
    "B1_chapter": ("chapter", "text"),
    "B2_segment": ("segment", "text"),
    "B3_element_draft": ("element", "delivery"),
    "B4_corpus_segment": ("corpus_segment", "delivery"),
    "B5_element_bind": ("element", "delivery"),
    "B6_entity": ("entity", "knowledge_graph"),
    "B7_relation": ("relation", "knowledge_graph"),
    "B8_evidence": ("evidence", "knowledge_graph"),
    "B9_confidence": ("confidence_assessment", "verification"),
    "B10_term": ("term", "meta"),
    "B11_cross_chapter_merge": ("entity", "knowledge_graph"),
    "P1_package_delivery": ("package_manifest", "delivery"),
}

STAGE_DEPENDENCIES = {
    "B2_segment": "B1_chapter",
    "B3_element_draft": "B2_segment",
    "B4_corpus_segment": "B3_element_draft",
    "B5_element_bind": "B4_corpus_segment",
    "B6_entity": "B5_element_bind",
    "B7_relation": "B6_entity",
    "B8_evidence": "B7_relation",
    "B9_confidence": "B8_evidence",
    "B10_term": "B9_confidence",
    "B11_cross_chapter_merge": "B10_term",
    "P1_package_delivery": "B11_cross_chapter_merge",
}

STAGE_DEFAULT_STATUSES = {
    "B5_element_bind": ("unreviewed", "revised"),
    "P1_package_delivery": ("draft_ai", "revised"),
}

STAGE_ALLOWED_DISPATCH_STATUSES = {
    "B5_element_bind": {"approved"},
    "P1_package_delivery": {"draft_ai", "revised"},
}

REVIEW_STATUSES = {
    "draft_ai",
    "machine_checking",
    "machine_failed",
    "pending_review",
    "approved",
    "needs_revision",
    "revised",
    "published",
    "rejected",
}

# These four fields are the only values that automation must never invent.
# Review status is derived by the workflow from the human decision.
MANDATORY_MANUAL_FIELDS = {
    "confidence_assessment": {"adjustment_reason"},
    "review_queue": {"review_comments", "human_decision"},
    "package_manifest": {"client_delivery_status"},
}

LOCAL_CONTROL_FIELDS = {
    "type",
    "feishu_record_id",
    "last_sync",
    "sync_content_hash",
    "review_queue_record_id",
    "review_queue_hash",
    "review_comments",
    "human_decision",
    "review_sync_status",
    "reviewer",
    "remote_deleted_at",
    "remote_deleted_record_id",
    "transaction_snapshot",
    "revision_note",
    "revision_before_hash",
    "revision_after_hash",
    "stage_review_statuses",
    "object_previous_review_status",
    "review_status",
    "applied_decision",
    "applied_content_hash",
    "decision_pulled_at",
    "history_event_id",
    "object_content_hash",
    "review_batch_record_id",
    "archived_at",
}

EXPECTED_FIELD_COUNTS = {
    "ingestion_batch": 10,
    "source": 21,
    "source_file": 8,
    "chapter": 7,
    "segment": 15,
    "corpus_segment": 15,
    "element": 10,
    "entity": 15,
    "evidence": 17,
    "confidence_assessment": 16,
    "relation": 16,
    "term": 11,
    "package_manifest": 13,
    "external_character": 10,
    "review_queue": 38,
    "review_batch": 21,
    "model_run": 17,
}

LOCAL_DATA_FIELDS = {
    "ingestion_batch": {"batch_id", "batch_name", "source_scope", "status", "imported_at", "imported_by", "tool_version", "description", "schema_version", "content_version"},
    "source": {"source_id", "title", "author", "dynasty_or_period", "source_classification", "source_genre", "sibu_category", "responsibility_type", "edition", "publisher", "publication_year", "language", "license_type", "access_level", "include_in_base", "chapter_count", "batch_id", "bibliographic_note", "created_at", "updated_at", "schema_version"},
    "source_file": {"file_id", "file_name", "file_path", "file_type", "file_hash", "page_count", "ocr_status", "source_id"},
    "chapter": {"chapter_id", "source_id", "chapter_title", "chapter_number", "schema_version", "content_version", "review_status"},
    "segment": {"segment_id", "source_id", "chapter_id", "file_id", "original_text", "normalized_text", "volume", "page_number", "sequence_number", "start_locator", "end_locator", "text_hash", "schema_version", "content_version", "review_status"},
    "corpus_segment": {"corpus_segment_id", "segment_id", "source_id", "chapter_id", "original_text", "base_confidence", "final_confidence", "review_status", "text_hash", "sequence_number", "schema_version", "content_version", "start_offset", "end_offset", "active_assessment_id"},
    "element": {"element_id", "segment_id", "corpus_segment_id", "entity_id", "element_type", "element_value", "review_status", "schema_version", "start_offset", "end_offset"},
    "entity": {"entity_id", "canonical_name", "aliases", "entity_type", "description", "disambiguation_note", "element_ids", "lunar_year", "lunar_month", "lunar_day", "season", "celestial", "review_status", "content_version", "schema_version"},
    "evidence": {"evidence_id", "corpus_segment_id", "annotated_text", "content", "author", "increment_type", "variant_detail", "modern_explanation", "annotation_source_id", "annotation_source_classification", "annotation_chapter_id", "annotation_corpus_segment_id", "related_entity_ids", "review_status", "content_version", "schema_version", "occurrence_index"},
    "confidence_assessment": {"assessment_id", "corpus_segment_id", "base_confidence", "consistency_level", "source_breadth", "source_independence", "final_confidence", "adjustment_reason", "controversy_status", "supporting_evidence_ids", "opposing_evidence_ids", "supersedes_id", "review_status", "content_version", "schema_version", "is_current"},
    "relation": {"relation_id", "from_entity_id", "to_entity_id", "relation_type", "description", "confidence", "lunar_year", "lunar_month", "lunar_day", "season", "celestial", "review_status", "content_version", "schema_version", "source_element_id", "action_predicate"},
    "term": {"term_id", "canonical_zh", "aliases", "term_category", "definition", "usage_context", "source_ids", "review_status", "content_version", "schema_version", "source_element_id"},
    "package_manifest": {"package_id", "package_name", "package_type", "status", "client_delivery_status", "corpus_segment_ids", "evidence_ids", "entity_ids", "relation_ids", "assessment_ids", "evidence_snapshot_id", "schema_version", "content_version"},
    "external_character": {"ext_char_id", "char_type", "internal_seq", "position", "character_desc", "substitute_char", "unicode_codepoint", "source_id", "created_at", "schema_version"},
}

REVIEW_FIELDS = {
    "review_queue": {
        "chapter_number", "machine_review_date", "assignee",
        "detail_payload", "chapter_id", "machine_review_notes", "pipeline_stage",
        "machine_review_status", "priority", "content_preview",
        "chapter_title", "pushed_at", "sync_status", "content_version",
        "object_title", "reviewer", "queue_id", "review_round", "human_decision",
        "object_type", "batch_id", "source_id", "sync_error",
        "machine_review_confidence", "assignment_status", "content_hash",
        "machine_review_model", "object_id", "review_status", "base_confidence",
        "review_comments", "data_layer", "source_path", "reviewed_at",
        "assignment_date", "source_name",
        "local_apply_status", "applied_at",
    },
    "review_batch": {
        "completed_at", "started_at", "notes", "batch_type",
        "depends_on_batch_id", "object_type", "fail_count", "operator",
        "rejected_count", "reviewer", "total_count", "batch_id", "data_layer",
        "success_count", "chapter_id", "status", "approved_count",
        "needs_revision_count", "pipeline_stage",
        "review_plan_id", "evidence_snapshot_id",
    },
    "model_run": {
        "model_name", "model_version", "object_id", "status", "chapter_id",
        "started_at", "input_tokens", "run_id", "error_message",
        "prompt_version", "output_tokens", "model_provider", "task_type",
        "completed_at", "batch_id", "cost_cny", "notes",
    },
}

EXPECTED_FIELD_NAMES = {**LOCAL_DATA_FIELDS, **REVIEW_FIELDS}

# Fields not listed here are plain text. Keeping the compact type contract in
# code makes live validation independent of whichever Base happens to be online.
FIELD_TYPE_OVERRIDES = {
    "ingestion_batch": {
        "imported_at": "datetime", "status": "select", "imported_by": "user",
    },
    "source": {
        "include_in_base": "checkbox", "created_at": "created_at",
        "updated_at": "updated_at", "batch_id": "link",
        "chapter_count": "number", "publication_year": "number",
        "access_level": "select", "language": "select", "license_type": "select",
        "responsibility_type": "select", "sibu_category": "select",
        "source_classification": "select", "source_genre": "select",
    },
    "source_file": {
        "source_id": "link", "page_count": "number", "file_type": "select",
        "ocr_status": "select",
    },
    "chapter": {
        "source_id": "link", "chapter_number": "number", "review_status": "select",
    },
    "segment": {
        "chapter_id": "link", "file_id": "link", "source_id": "link",
        "page_number": "number", "sequence_number": "number",
        "review_status": "select",
    },
    "corpus_segment": {
        "active_assessment_id": "link", "chapter_id": "link",
        "segment_id": "link", "source_id": "link", "end_offset": "number",
        "sequence_number": "number", "start_offset": "number",
        "base_confidence": "select", "final_confidence": "select",
        "review_status": "select",
    },
    "element": {
        "corpus_segment_id": "link", "entity_id": "link", "segment_id": "link",
        "end_offset": "number", "start_offset": "number",
        "element_type": "select", "review_status": "select",
    },
    "entity": {
        "element_ids": "link", "entity_type": "select", "review_status": "select",
    },
    "evidence": {
        "annotation_chapter_id": "link", "annotation_corpus_segment_id": "link",
        "annotation_source_id": "link", "corpus_segment_id": "link",
        "related_entity_ids": "link",
        "annotation_source_classification": "lookup",
        "occurrence_index": "number", "increment_type": "select",
        "review_status": "select",
    },
    "confidence_assessment": {
        "is_current": "checkbox", "corpus_segment_id": "link",
        "opposing_evidence_ids": "link", "supersedes_id": "link",
        "supporting_evidence_ids": "link", "base_confidence": "select",
        "consistency_level": "select", "controversy_status": "select",
        "final_confidence": "select", "review_status": "select",
        "source_breadth": "select", "source_independence": "select",
    },
    "relation": {
        "from_entity_id": "link", "source_element_id": "link",
        "to_entity_id": "link", "confidence": "select",
        "relation_type": "select", "review_status": "select",
    },
    "term": {
        "source_element_id": "link", "source_ids": "link",
        "review_status": "select", "term_category": "select",
    },
    "package_manifest": {
        "client_delivery_status": "select", "package_type": "select",
        "status": "select",
    },
    "external_character": {
        "created_at": "created_at", "source_id": "link", "char_type": "select",
    },
    "review_queue": {
        **{name: "datetime" for name in {
            "assignment_date",
            "machine_review_date", "pushed_at", "reviewed_at", "applied_at",
        }},
        "chapter_number": "number", "review_round": "number",
        **{name: "select" for name in {
            "assignment_status", "base_confidence", "data_layer",
            "human_decision", "machine_review_confidence",
            "machine_review_status", "object_type", "pipeline_stage", "priority",
            "review_status", "sync_status", "local_apply_status",
        }},
        "assignee": "user", "reviewer": "user",
    },
    "review_batch": {
        "completed_at": "datetime", "started_at": "datetime",
        **{name: "number" for name in {
            "approved_count", "fail_count", "needs_revision_count",
            "rejected_count", "success_count", "total_count",
        }},
        **{name: "select" for name in {
            "batch_type", "data_layer", "object_type", "pipeline_stage", "status",
        }},
        "reviewer": "user",
    },
    "model_run": {
        "completed_at": "datetime", "started_at": "datetime",
        "cost_cny": "number", "input_tokens": "number", "output_tokens": "number",
        "model_provider": "select", "status": "select", "task_type": "select",
    },
}

EXPECTED_FIELD_TYPES = {
    record_type: {
        name: FIELD_TYPE_OVERRIDES.get(record_type, {}).get(name, "text")
        for name in names
    }
    for record_type, names in EXPECTED_FIELD_NAMES.items()
}

# These workbench roles identify one current operator. Keeping the contract
# explicit prevents a Base UI edit from silently changing their value shape.
EXPECTED_FIELD_MULTIPLE = {
    ("review_queue", "assignee"): False,
    ("review_queue", "reviewer"): False,
    ("review_batch", "reviewer"): False,
}

CONFIDENCE_OPTIONS = {"A", "B", "C", "D", "S"}
REVIEW_STATUS_OPTIONS = set(REVIEW_STATUSES)
PIPELINE_STAGE_OPTIONS = set(PIPELINE_STAGES)
REVIEW_OBJECT_OPTIONS = {object_type for object_type, _layer in PIPELINE_STAGES.values()}

EXPECTED_SELECT_OPTIONS = {
    ("ingestion_batch", "status"): {"completed", "failed", "pending", "running"},
    ("source", "sibu_category"): {"ji", "jing", "other", "shi", "zi"},
    ("source", "source_genre"): {
        "biannian", "dili", "jibu", "jizhuanti", "other", "yeshi",
        "zhengshi", "zhengshu", "zibu",
    },
    ("source", "language"): {"en", "ja", "zh-CN", "zh-Hant"},
    ("source", "responsibility_type"): {
        "bian", "ji", "jiao", "ke", "other", "shu", "zhu", "zhuan",
    },
    ("source", "access_level"): {"controlled", "open", "registered"},
    ("source", "license_type"): {"CC-BY", "CC-BY-SA", "CC0", "restricted", "unknown"},
    ("source", "source_classification"): {
        "A_正史", "B_权威注疏考据", "C_通鉴史论", "D_文学演绎", "S_实物证据",
    },
    ("source_file", "ocr_status"): {"done", "failed", "not_needed", "pending"},
    ("source_file", "file_type"): {
        "ebook", "image", "pdf", "text", "transcription", "txt",
    },
    **{
        (record_type, "review_status"): REVIEW_STATUS_OPTIONS
        for record_type in {
            "chapter", "segment", "corpus_segment", "element", "entity",
            "evidence", "confidence_assessment", "relation", "term",
        }
    },
    ("corpus_segment", "base_confidence"): CONFIDENCE_OPTIONS,
    ("corpus_segment", "final_confidence"): CONFIDENCE_OPTIONS,
    ("element", "element_type"): {
        "action", "event", "location", "object", "organization", "person", "term", "time",
    },
    ("entity", "entity_type"): {
        "concept", "economic_context", "event", "location", "object",
        "organization", "person", "polity", "time",
    },
    ("evidence", "increment_type"): {
        "background", "同源复述", "新决策链条", "新历史假设", "新战术细节",
        "新战略后果", "新政治分析", "纯注释",
    },
    ("confidence_assessment", "consistency_level"): {
        "single_source", "存在矛盾", "完全一致", "部分一致有差异", "重大矛盾",
    },
    ("confidence_assessment", "final_confidence"): CONFIDENCE_OPTIONS,
    ("confidence_assessment", "base_confidence"): CONFIDENCE_OPTIONS,
    ("confidence_assessment", "source_independence"): {
        "cross_verified", "different_tradition", "same_tradition", "single_source",
    },
    ("confidence_assessment", "controversy_status"): {
        "major", "minor", "no_controversy", "none", "unresolved",
    },
    ("confidence_assessment", "source_breadth"): {
        "2个以上独立来源", "仅1个独立来源", "无交叉来源",
    },
    ("relation", "confidence"): CONFIDENCE_OPTIONS,
    ("relation", "relation_type"): {
        "alliance", "antagonism", "created_by", "described_by", "excavated_at",
        "family", "has_material", "located_at", "other", "participated_in",
        "possession", "produced_at", "subordinate",
    },
    ("term", "term_category"): {
        "format", "geographical", "historiographical", "military",
        "official_title", "ritual",
    },
    ("package_manifest", "status"): {
        "delivered", "draft", "generating", "published", "reviewing",
    },
    ("package_manifest", "package_type"): {
        "character_package", "economic_package", "event_package", "full",
    },
    ("package_manifest", "client_delivery_status"): {
        "completed", "in_progress", "pending",
    },
    ("external_character", "char_type"): {"rare", "taboo", "unencoded", "variant"},
    ("review_queue", "data_layer"): {
        "delivery", "knowledge_graph", "meta", "text", "verification",
    },
    ("review_queue", "object_type"): REVIEW_OBJECT_OPTIONS,
    ("review_queue", "pipeline_stage"): PIPELINE_STAGE_OPTIONS,
    ("review_queue", "review_status"): REVIEW_STATUS_OPTIONS,
    ("review_queue", "machine_review_status"): {"failed", "passed", "pending"},
    ("review_queue", "sync_status"): {
        "conflict", "draft", "pending_sync", "sync_failed", "synced",
    },
    ("review_queue", "local_apply_status"): {
        "pending", "decision_pulled", "applied", "conflict", "apply_failed",
    },
    ("review_queue", "base_confidence"): CONFIDENCE_OPTIONS,
    ("review_queue", "priority"): {"high", "low", "medium"},
    ("review_queue", "assignment_status"): {
        "assigned", "completed", "in_progress", "returned", "unassigned",
    },
    ("review_queue", "machine_review_confidence"): CONFIDENCE_OPTIONS,
    ("review_queue", "human_decision"): {"approved", "needs_revision", "rejected"},
    ("review_batch", "status"): {
        "cancelled", "completed", "failed", "partial", "running", "waiting_dependency",
    },
    ("review_batch", "data_layer"): {
        "delivery", "knowledge_graph", "meta", "text", "verification",
    },
    ("review_batch", "object_type"): REVIEW_OBJECT_OPTIONS,
    ("review_batch", "pipeline_stage"): PIPELINE_STAGE_OPTIONS,
    ("review_batch", "batch_type"): {"cleanup", "pull", "push", "sync"},
    ("model_run", "task_type"): {
        "annotation", "classification", "extraction", "summary", "verification",
    },
    ("model_run", "status"): {"completed", "failed", "running", "timeout"},
    ("model_run", "model_provider"): {"deepseek", "moonshot", "openai", "other", "zhipu"},
}

SOURCE_PROFILES = {
    "史记": {
        "source_key": "SRC_HAN_001",
        "subdir": "src_han_001",
        "dynasty": "HAN",
        "classification": "A_正史",
        "independence_group": "shiji",
    },
    "汉书": {
        "source_key": "SRC_HAN_002",
        "subdir": "src_han_002",
        "dynasty": "HAN",
        "classification": "A_正史",
        "independence_group": "hanshu",
    },
    "史记集解": {
        "source_key": "SRC_LIU_SONG_001",
        "subdir": "src_liu_song_001",
        "dynasty": "LIUSONG",
        "classification": "B_权威注疏考据",
        "independence_group": "shiji_commentary",
    },
    "资治通鉴": {
        "source_key": "SRC_SONG_001",
        "subdir": "src_song_001",
        "dynasty": "SONG",
        "classification": "C_通鉴史论",
        "independence_group": "zizhi",
    },
    "史记索隐": {
        "source_key": "SRC_TANG_001",
        "subdir": "src_tang_001",
        "dynasty": "TANG",
        "classification": "B_权威注疏考据",
        "independence_group": "shiji_commentary",
    },
    "史记正义": {
        "source_key": "SRC_TANG_002",
        "subdir": "src_tang_002",
        "dynasty": "TANG",
        "classification": "B_权威注疏考据",
        "independence_group": "shiji_commentary",
    },
}

CLASSIFICATION_TO_CONFIDENCE = {
    "S_实物证据": "S",
    "A_正史": "A",
    "B_权威注疏考据": "B",
    "C_通鉴史论": "C",
    "D_文学演绎": "D",
}

SELECT_VALUE_ALIASES = {
    "source_classification": {
        "S": "S_实物证据",
        "实物证据": "S_实物证据",
        "A": "A_正史",
        "正史": "A_正史",
        "B": "B_权威注疏考据",
        "权威注疏考据": "B_权威注疏考据",
        "C": "C_通鉴史论",
        "通鉴史论": "C_通鉴史论",
        "D": "D_文学演绎",
        "文学演绎": "D_文学演绎",
    },
    "source_genre": {
        "正史": "zhengshi",
        "野史": "yeshi",
        "编年": "biannian",
        "編年": "biannian",
        "纪传体": "jizhuanti",
        "紀傳體": "jizhuanti",
        "注疏": "other",
    },
    "sibu_category": {"经": "jing", "史": "shi", "子": "zi", "集": "ji"},
    "responsibility_type": {"撰": "zhuan", "注": "zhu", "疏": "shu", "校": "jiao", "编": "bian", "辑": "ji", "刻": "ke"},
    "language": {"文言文": "zh-Hant", "繁体中文": "zh-Hant", "简体中文": "zh-CN"},
    "access_level": {"public": "open", "开放": "open"},
    "license_type": {"public_domain": "CC0"},
}

def normalize_select_value(field_name: str, value: object) -> object:
    if not isinstance(value, str):
        return value
    return SELECT_VALUE_ALIASES.get(field_name, {}).get(value, value)


def source_profile(title: str) -> dict[str, str]:
    # Imported lazily to avoid a settings/catalog import cycle during startup.
    from source_catalog import source_profile_for

    return source_profile_for(title)
