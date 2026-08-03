"""Canonical paths for local business data and workflow state."""

from __future__ import annotations

import hashlib
from pathlib import Path

from settings import CONTROL_ROOT, SOURCE_PROFILES, VAULT_ROOT


PART_SIZE = 1000


def part_name(sequence: int, size: int = PART_SIZE) -> str:
    return f"part_{((max(1, sequence) - 1) // size) + 1:04d}"


def source_file_path(source_key: str, stem: str) -> Path:
    return VAULT_ROOT / "02_source_file" / source_key / f"{stem}.md"


def chapter_path(source_key: str, chapter_key: str) -> Path:
    return VAULT_ROOT / "03_chapter" / source_key / f"{chapter_key}.md"


def chapter_record_path(
    directory: str,
    source_key: str,
    chapter_key: str,
    sequence: int,
    stem: str,
) -> Path:
    return VAULT_ROOT / directory / source_key / chapter_key / part_name(sequence) / f"{stem}.md"


def global_hashed_path(directory: str, category: str, stem: str) -> Path:
    bucket = hashlib.sha256(stem.encode("utf-8")).hexdigest()[:2]
    return VAULT_ROOT / directory / category / bucket / f"{stem}.md"


def review_batch_path(stage: str, batch_id: str, created_at: str) -> Path:
    month = created_at[:7].replace("-", "")
    return VAULT_ROOT / "13_review" / "review_batch" / month / stage / f"{batch_id}.md"


def review_queue_path(stage: str, batch_id: str, queue_id: str) -> Path:
    return VAULT_ROOT / "13_review" / "review_queue" / stage / batch_id / f"{queue_id}.md"


def model_run_path(task_type: str, run_id: str, created_at: str) -> Path:
    month = created_at[:7].replace("-", "")
    bucket = hashlib.sha256(run_id.encode("utf-8")).hexdigest()[:2]
    return VAULT_ROOT / "15_model_run" / month / task_type / bucket / f"{run_id}.md"


def review_plan_path(plan_id: str) -> Path:
    return CONTROL_ROOT / "review_plans" / f"{plan_id}.json"


def ensure_layout() -> list[Path]:
    directories = [
        CONTROL_ROOT / "jobs",
        CONTROL_ROOT / "review_plans",
        CONTROL_ROOT / "snapshots",
        CONTROL_ROOT / "review_history",
        CONTROL_ROOT / "review_latest",
        CONTROL_ROOT / "evidence_scopes",
        CONTROL_ROOT / "evidence_snapshots",
        CONTROL_ROOT / "evidence_candidates",
        CONTROL_ROOT / "assessment_runs",
        CONTROL_ROOT / "transactions",
        CONTROL_ROOT / "transfer_logs",
        CONTROL_ROOT / "id_registry",
        CONTROL_ROOT / "locks",
        CONTROL_ROOT / "cache",
        VAULT_ROOT / "13_review" / "review_batch",
        VAULT_ROOT / "13_review" / "review_queue",
    ]
    source_keys = sorted({profile["subdir"] for profile in SOURCE_PROFILES.values()})
    for name in (
        "02_source_file",
        "03_chapter",
        "04_segment",
        "05_corpus_segment",
        "06_element",
        "08_evidence",
        "09_confidence_assessment",
        "10_relation",
        "14_external_character",
    ):
        directories.extend(VAULT_ROOT / name / source_key for source_key in source_keys)
    directories.extend(
        VAULT_ROOT / "07_entity" / entity_type
        for entity_type in (
            "person",
            "event",
            "location",
            "organization",
            "polity",
            "economic_context",
            "concept",
            "object",
            "time",
        )
    )
    directories.extend(
        VAULT_ROOT / "11_term" / category
        for category in (
            "historiographical",
            "format",
            "official_title",
            "geographical",
            "ritual",
            "military",
        )
    )
    directories.extend(
        VAULT_ROOT / "12_package_manifest" / package_type
        for package_type in (
            "character_package",
            "event_package",
            "economic_package",
            "full",
        )
    )
    for directory in directories:
        directory.mkdir(parents=True, exist_ok=True)
    return directories
