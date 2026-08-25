#!/usr/bin/env python3
"""Single public CLI for the Gigahistoria local pipeline and Base workflow."""

from __future__ import annotations

import argparse
import json
import os
from contextlib import nullcontext
from pathlib import Path
import sys


def _preconfigure_home() -> None:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--home")
    args, _unknown = parser.parse_known_args()
    if args.home:
        os.environ["GIGAHISTORIA_HOME"] = str(Path(args.home).expanduser().resolve())


_preconfigure_home()

from assessment_workflow import generate_assessments
from audit_workflow import capture_snapshot
from bootstrap_workflow import bootstrap_sources, get_ingestion_batch
from corpus_ai_workflow import preview_ai_corpus_split, run_ai_corpus_split
from directory_layout import ensure_layout
from doctor_workflow import inspect_database, render_report as render_doctor_report
from evidence_workflow import (
    EvidenceWorkflowError,
    build_snapshot,
    create_scope,
    generate_candidates,
    migrate_snapshot_hash_policy,
    prepare_scope_corpus,
    read_scope,
    read_snapshot,
)
from element_ai_workflow import preview_ai_extraction, run_ai_extraction
from generate_semantic_assets import (
    bind_elements,
    generate as generate_semantic,
)
from generate_traceability import generate as generate_traceability
from generate_trial_html_report import render as render_trial_report
from local_ids import migrate_business_ids
from package_workflow import generate_package
from relation_ai_workflow import (
    preview_ai_relations,
    preview_relation_reset,
    reset_relations,
    run_ai_relations,
)
from review_workflow import (
    ReviewWorkflowError,
    archive_review_plan,
    apply_review_decisions,
    cancel_review_plan,
    create_b11_review_plan,
    create_review_plan,
    compact_review_queue,
    dispatch_review_plan,
    plan_summary,
    publish_objects,
    read_plan,
    refresh_reviews,
    resubmit_review_queue,
    revise_review_queue,
    rollback_review_event,
    set_review_plan_priority,
    show_stage_gate,
    trial_approve_review_plan,
    waive_stage,
)
from settings import ALL_TABLES, CONTROL_ROOT, PIPELINE_STAGES
from sync_feishu import LarkError, schema_summary
from review_platform import create_review_client
from validate_assets import local_check, schema_check
from vault_io import workflow_lock


def add_review_scope(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--source", help="Source title, local source key, or source note stem."
    )
    parser.add_argument("--chapter", help="Chapter title or local chapter key.")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--home",
        default=os.environ.get("GIGAHISTORIA_HOME", ""),
        help="Existing Gigahistoria database root (or set GIGAHISTORIA_HOME)",
    )
    sub = parser.add_subparsers(dest="group", required=True)

    doctor = sub.add_parser("doctor", help="Read-only compatibility check.")
    doctor.add_argument("--json", action="store_true")
    doctor.add_argument(
        "--home",
        dest="doctor_home",
        default=os.environ.get("GIGAHISTORIA_HOME", ""),
        help="Existing Gigahistoria database root",
    )

    layout = sub.add_parser(
        "layout", help="Initialize the canonical internal directory layout."
    )
    layout_sub = layout.add_subparsers(dest="command", required=True)
    layout_sub.add_parser("init")
    migrate = layout_sub.add_parser("migrate-local-only")
    migrate.add_argument("--dry-run", action="store_true")
    bootstrap = layout_sub.add_parser("bootstrap-sources")
    bootstrap.add_argument("--dry-run", action="store_true")
    bootstrap.add_argument("--batch-name", required=True)
    bootstrap.add_argument("--description", required=True)
    bootstrap.add_argument("--sources", nargs="+", required=True)
    bootstrap.add_argument("--include-in-base", nargs="*", default=[])

    generate = sub.add_parser(
        "generate", help="Generate local authoritative business notes."
    )
    generate_sub = generate.add_subparsers(dest="command", required=True)
    traceability = generate_sub.add_parser("traceability")
    add_review_scope(traceability)
    traceability.add_argument("--dry-run", action="store_true")
    traceability.add_argument("--reset", action="store_true")
    traceability.add_argument("--force", action="store_true")
    traceability.add_argument("--batch-id", required=True)
    semantic = generate_sub.add_parser("semantic")
    semantic.add_argument("--limit", type=int)
    semantic.add_argument("--dry-run", action="store_true")
    add_review_scope(semantic)
    element = generate_sub.add_parser("element")
    element.add_argument("--limit", type=int)
    element.add_argument("--dry-run", action="store_true")
    add_review_scope(element)
    corpus_split = generate_sub.add_parser("corpus-split")
    corpus_split.add_argument("--dry-run", action="store_true")
    add_review_scope(corpus_split)
    element_bind = generate_sub.add_parser("element-bind")
    element_bind.add_argument("--limit", type=int)
    element_bind.add_argument("--dry-run", action="store_true")
    add_review_scope(element_bind)
    relation = generate_sub.add_parser("relation")
    relation.add_argument("--dry-run", action="store_true")
    add_review_scope(relation)

    relation_admin = sub.add_parser(
        "relation", help="Inspect or safely reset Relation drafts."
    )
    relation_sub = relation_admin.add_subparsers(dest="command", required=True)
    relation_reset = relation_sub.add_parser("reset")
    add_review_scope(relation_reset)
    relation_reset.add_argument("--dry-run", action="store_true")

    evidence = sub.add_parser(
        "evidence", help="Manage Evidence scopes, snapshots, and B8 candidates."
    )
    evidence_sub = evidence.add_subparsers(dest="command", required=True)
    evidence_scope = evidence_sub.add_parser("scope-create")
    evidence_scope.add_argument("--file", required=True, type=Path)
    evidence_scope.add_argument("--dry-run", action="store_true")
    evidence_index = evidence_sub.add_parser("index")
    evidence_index.add_argument("--scope", required=True)
    evidence_index.add_argument("--incremental", action="store_true")
    evidence_index.add_argument("--allow-partial", action="store_true")
    evidence_index.add_argument("--dry-run", action="store_true")
    evidence_prepare = evidence_sub.add_parser("corpus-prepare")
    evidence_prepare.add_argument("--scope", required=True)
    evidence_prepare.add_argument("--dry-run", action="store_true")
    evidence_prepare.add_argument("--confirm", action="store_true")
    evidence_candidates = evidence_sub.add_parser("candidates")
    evidence_candidates.add_argument("--snapshot", required=True)
    evidence_candidates.add_argument("--threshold", type=float, default=0.18)
    evidence_candidates.add_argument("--top-k", type=int, default=5)
    evidence_candidates.add_argument("--dry-run", action="store_true")
    evidence_show = evidence_sub.add_parser("show")
    evidence_show.add_argument("--scope")
    evidence_show.add_argument("--snapshot")
    evidence_migrate = evidence_sub.add_parser("migrate-hash-policy")
    evidence_migrate.add_argument("--snapshot", required=True)
    evidence_migrate.add_argument("--dry-run", action="store_true")
    evidence_migrate.add_argument("--confirm", action="store_true")

    assessment = sub.add_parser(
        "assessment", help="Generate B9 drafts from approved Evidence."
    )
    assessment_sub = assessment.add_subparsers(dest="command", required=True)
    assessment_generate = assessment_sub.add_parser("generate")
    assessment_generate.add_argument("--snapshot", required=True)
    assessment_generate.add_argument("--dry-run", action="store_true")

    package = sub.add_parser(
        "package", help="Build a delivery manifest from approved local data."
    )
    package_sub = package.add_subparsers(dest="command", required=True)
    package_generate = package_sub.add_parser("generate")
    package_generate.add_argument("--snapshot", required=True)
    package_generate.add_argument("--dry-run", action="store_true")

    sync = sub.add_parser(
        "sync",
        help="Inspect live schemas; business data synchronization is disabled.",
    )
    sync_sub = sync.add_subparsers(dest="command", required=True)
    sync_sub.add_parser("schema")

    review = sub.add_parser(
        "review", help="Plan, dispatch, refresh, and apply human review."
    )
    review_sub = review.add_subparsers(dest="command", required=True)
    plan = review_sub.add_parser(
        "plan", help="Create a local ReviewPlan without writing Base."
    )
    plan.add_argument(
        "--stage",
        required=True,
        choices=sorted(
            stage for stage in PIPELINE_STAGES if stage != "B11_cross_chapter_merge"
        ),
    )
    add_review_scope(plan)
    plan.add_argument("--batch-size", type=int, default=500)
    plan.add_argument("--status", action="append", dest="statuses")
    plan.add_argument("--limit", type=int)
    plan.add_argument("--depends-on", action="append", default=[])
    plan_b11 = review_sub.add_parser("plan-b11")
    plan_b11.add_argument("--file", required=True, type=Path)
    plan_b11.add_argument("--batch-size", type=int, default=500)
    plan_b11.add_argument("--depends-on", action="append", default=[])
    show = review_sub.add_parser("show")
    show.add_argument("--plan", required=True)
    priority = review_sub.add_parser("priority")
    priority.add_argument("--plan", required=True)
    priority.add_argument("--batches")
    priority.add_argument(
        "--priority", required=True, choices=("high", "medium", "low")
    )
    dispatch = review_sub.add_parser("dispatch")
    dispatch.add_argument("--plan", required=True)
    dispatch.add_argument(
        "--batches", help="Indexes such as 1,3,5-7. Omit for all planned batches."
    )
    dispatch.add_argument(
        "--reviewer-id",
        help="Feishu open_id assigned to ReviewBatch.reviewer and ReviewQueue.assignee.",
    )
    dispatch.add_argument("--dry-run", action="store_true")
    refresh = review_sub.add_parser("refresh")
    refresh.add_argument("--plan", required=True)
    refresh.add_argument("--batches")
    refresh.add_argument("--apply", action="store_true")
    refresh.add_argument("--reviewer-id")
    apply_parser = review_sub.add_parser("apply")
    apply_parser.add_argument("--plan", required=True)
    apply_parser.add_argument("--batches")
    apply_parser.add_argument("--reviewer-id")
    finalize = review_sub.add_parser("finalize")
    finalize.add_argument("--plan", required=True)
    finalize.add_argument("--batches")
    finalize.add_argument("--reviewer-id")
    compact = review_sub.add_parser("compact")
    compact.add_argument("--keep-completed-batches", type=int, default=1)
    compact.add_argument("--completed-retention-days", type=int, default=30)
    compact.add_argument("--model-run-retention-days", type=int, default=90)
    compact.add_argument("--dry-run", action="store_true")
    compact.add_argument("--confirm", action="store_true")
    revise = review_sub.add_parser("revise")
    revise.add_argument("--queue", required=True)
    revise.add_argument("--note", required=True)
    revise.add_argument(
        "--fields-json",
        default="",
        help="JSON object containing existing business fields to update",
    )
    revise.add_argument(
        "--body-file",
        default="",
        help="UTF-8 file containing the complete revised Markdown body",
    )
    revise.add_argument("--dry-run", action="store_true")
    resubmit = review_sub.add_parser("resubmit")
    resubmit.add_argument("--queue", required=True)
    cancel = review_sub.add_parser("cancel")
    cancel.add_argument("--plan", required=True)
    cancel.add_argument("--dry-run", action="store_true")
    cancel.add_argument("--confirm", action="store_true")
    archive = review_sub.add_parser("archive")
    archive.add_argument("--plan", required=True)
    archive.add_argument("--dry-run", action="store_true")
    publish = review_sub.add_parser("publish")
    add_review_scope(publish)
    publish.add_argument("--dry-run", action="store_true")
    publish.add_argument("--confirm", action="store_true")
    rollback = review_sub.add_parser("rollback")
    rollback.add_argument("--event-id", required=True)
    rollback.add_argument("--dry-run", action="store_true")
    rollback.add_argument("--confirm", action="store_true")
    gate_show = review_sub.add_parser("stage-show")
    gate_show.add_argument("--stage", required=True, choices=sorted(PIPELINE_STAGES))
    gate_show.add_argument("--chapter-id")
    gate_waive = review_sub.add_parser("stage-waive")
    gate_waive.add_argument("--stage", required=True, choices=sorted(PIPELINE_STAGES))
    gate_waive.add_argument("--chapter-id", required=True)
    gate_waive.add_argument("--reason", required=True)
    gate_waive.add_argument("--source", default="")
    gate_waive.add_argument("--chapter", default="")
    trial_approve = review_sub.add_parser("trial-approve")
    trial_approve.add_argument("--plan", required=True)
    trial_approve.add_argument("--batches")
    trial_approve.add_argument("--reviewer-id")
    trial_approve.add_argument("--dry-run", action="store_true")
    trial_approve.add_argument("--confirm-trial", action="store_true")

    validate = sub.add_parser("validate", help="Validate live schema and local notes.")
    validate_sub = validate.add_subparsers(dest="command", required=True)
    validate_sub.add_parser("schema")
    local = validate_sub.add_parser("local")
    local.add_argument("--directory", choices=sorted(ALL_TABLES))
    local.add_argument("--limit", type=int)
    local.add_argument("--fix", action="store_true")

    audit = sub.add_parser("audit", help="Capture reproducible workflow snapshots.")
    audit_sub = audit.add_subparsers(dest="command", required=True)
    audit_snapshot = audit_sub.add_parser("snapshot")
    audit_snapshot.add_argument("--run", required=True)
    audit_snapshot.add_argument("--step", required=True)
    audit_snapshot.add_argument("--operation", required=True)
    audit_snapshot.add_argument("--executed-command", required=True)
    audit_snapshot.add_argument("--note", default="")
    audit_snapshot.add_argument("--feishu", action="store_true")
    audit_report = audit_sub.add_parser("report")
    audit_report.add_argument("--run", required=True)
    audit_report.add_argument("--output", required=True, type=Path)
    return parser


def print_counts(title: str, counts: dict[str, object]) -> None:
    print(title)
    for key, value in counts.items():
        print(f"  {key}: {value}")


def mutation_lock(dry_run: bool = False):
    return (
        nullcontext()
        if dry_run
        else workflow_lock(CONTROL_ROOT / "locks" / "workflow.lock")
    )


def run(args: argparse.Namespace) -> int:
    if args.group == "doctor":
        if args.json and hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8")
        home = Path(args.doctor_home).expanduser().resolve() if args.doctor_home else None
        report = inspect_database(home) if home else inspect_database()
        print(
            json.dumps(report, ensure_ascii=False, indent=2)
            if args.json
            else render_doctor_report(report)
        )
        return 0 if report["compatible"] else 2

    if args.group == "audit":
        if args.command == "report":
            render_trial_report(args.run, args.output)
            print(args.output)
            return 0
        result = capture_snapshot(
            args.run,
            args.step,
            args.operation,
            args.executed_command,
            args.feishu,
            args.note,
        )
        print_counts("AUDIT SNAPSHOT", result)
        return 0

    if args.group == "layout":
        if args.command == "init":
            paths = ensure_layout()
            print(f"Initialized {len(paths)} internal directories.")
        elif args.command == "migrate-local-only":
            print_counts(
                "LOCAL-ONLY MIGRATION DRY RUN"
                if args.dry_run
                else "LOCAL-ONLY MIGRATION",
                migrate_business_ids(dry_run=args.dry_run),
            )
        else:
            with mutation_lock(args.dry_run):
                result = bootstrap_sources(
                    args.dry_run,
                    args.batch_name,
                    "",
                    args.description,
                    args.include_in_base,
                    args.sources,
                )
            print_counts(
                "BOOTSTRAP DRY RUN" if args.dry_run else "BOOTSTRAP",
                result,
            )
        return 0

    if args.group == "relation":
        with mutation_lock(args.dry_run):
            result = (
                preview_relation_reset(args.source or "", args.chapter or "")
                if args.dry_run
                else reset_relations(args.source or "", args.chapter or "")
            )
        print_counts(
            "RELATION RESET DRY RUN" if args.dry_run else "RELATION RESET", result
        )
        return 0

    if args.group == "generate":
        with mutation_lock(args.dry_run):
            if args.command == "traceability":
                batch = get_ingestion_batch(args.batch_id)
                allowed = {row["title"] for row in batch["sources"]}
                if not args.source or args.source not in allowed:
                    raise RuntimeError(
                        f"--source 必须属于导入批次 {args.batch_id}: {sorted(allowed)}"
                    )
                batch_source = next(
                    row for row in batch["sources"] if row["title"] == args.source
                )
                counts = generate_traceability(
                    args.dry_run,
                    args.source,
                    args.chapter,
                    args.reset,
                    args.force,
                    batch_source.get("snapshot_path") or None,
                )
            elif args.command == "semantic":
                counts = generate_semantic(
                    args.dry_run,
                    args.limit,
                    args.source,
                    args.chapter,
                )
            elif args.command == "element":
                counts = (
                    preview_ai_extraction(
                        args.source or "", args.chapter or "", args.limit
                    )
                    if args.dry_run
                    else run_ai_extraction(
                        args.source or "", args.chapter or "", args.limit
                    )
                )
            elif args.command == "corpus-split":
                counts = (
                    preview_ai_corpus_split(args.source or "", args.chapter or "")
                    if args.dry_run
                    else run_ai_corpus_split(args.source or "", args.chapter or "")
                )
            elif args.command == "element-bind":
                counts = bind_elements(
                    args.dry_run,
                    args.limit,
                    args.source,
                    args.chapter,
                )
            else:
                counts = (
                    preview_ai_relations(args.source or "", args.chapter or "")
                    if args.dry_run
                    else run_ai_relations(args.source or "", args.chapter or "")
                )
        print_counts("DRY RUN" if args.dry_run else "GENERATED", counts)
        return 0

    if args.group == "evidence":
        dry_run = bool(getattr(args, "dry_run", False))
        with mutation_lock(dry_run):
            if args.command == "scope-create":
                payload = create_scope(args.file, dry_run)
            elif args.command == "index":
                payload = build_snapshot(
                    args.scope,
                    args.incremental,
                    args.allow_partial,
                    dry_run,
                )
            elif args.command == "corpus-prepare":
                payload = prepare_scope_corpus(
                    args.scope,
                    args.dry_run,
                    args.confirm,
                )
            elif args.command == "candidates":
                payload = generate_candidates(
                    args.snapshot,
                    args.threshold,
                    args.top_k,
                    dry_run,
                )
            elif args.command == "migrate-hash-policy":
                payload = migrate_snapshot_hash_policy(
                    args.snapshot,
                    args.dry_run,
                    args.confirm,
                )
            elif args.scope:
                payload = read_scope(args.scope)
            elif args.snapshot:
                payload = read_snapshot(args.snapshot)
            else:
                raise EvidenceWorkflowError(
                    "evidence show requires --scope or --snapshot"
                )
        print_counts("EVIDENCE", payload)
        return 0

    if args.group == "assessment":
        with mutation_lock(args.dry_run):
            counts = generate_assessments(args.snapshot, args.dry_run)
        print_counts("ASSESSMENT DRY RUN" if args.dry_run else "ASSESSMENT", counts)
        return 0

    if args.group == "package":
        with mutation_lock(args.dry_run):
            counts = generate_package(args.snapshot, args.dry_run)
        print_counts("PACKAGE DRY RUN" if args.dry_run else "PACKAGE", counts)
        return 0

    if args.group == "review" and args.command == "plan":
        with mutation_lock():
            plan = create_review_plan(
                args.stage,
                args.source,
                args.chapter,
                args.batch_size,
                args.statuses,
                args.limit,
                args.depends_on,
            )
        print(plan_summary(plan))
        return 0
    if args.group == "review" and args.command == "plan-b11":
        with mutation_lock():
            plan = create_b11_review_plan(
                args.file,
                args.batch_size,
                args.depends_on,
            )
        print(plan_summary(plan))
        return 0
    if args.group == "review" and args.command == "show":
        print(plan_summary(read_plan(args.plan)))
        return 0
    if args.group == "review" and args.command == "stage-show":
        rows = show_stage_gate(args.stage, args.chapter_id)
        print_counts("STAGE GATE", {"count": len(rows), "rows": rows})
        return 0
    if args.group == "review" and args.command == "stage-waive":
        with mutation_lock():
            row = waive_stage(
                args.stage,
                args.chapter_id,
                args.reason,
                args.source,
                args.chapter,
            )
        print_counts("STAGE WAIVER", row)
        return 0
    if args.group == "review" and args.command == "trial-approve" and args.dry_run:
        result = trial_approve_review_plan(
            None,
            args.plan,
            args.batches,
            args.reviewer_id,
            True,
            False,
        )
        print_counts("TRIAL APPROVAL DRY RUN", result)
        return 0
    if args.group == "review" and args.command == "priority":
        with mutation_lock():
            print(
                plan_summary(
                    set_review_plan_priority(args.plan, args.batches, args.priority)
                )
            )
        return 0
    if args.group == "review" and args.command == "revise":
        if not args.fields_json and not args.body_file:
            raise RuntimeError("review revise requires --fields-json or --body-file")
        field_updates = json.loads(args.fields_json) if args.fields_json else {}
        if not isinstance(field_updates, dict):
            raise RuntimeError("--fields-json must contain a JSON object")
        revised_body = (
            Path(args.body_file).read_text(encoding="utf-8") if args.body_file else None
        )
        with mutation_lock(args.dry_run):
            result = revise_review_queue(
                args.queue,
                args.note,
                field_updates,
                revised_body,
                args.dry_run,
            )
        print_counts("REVIEW REVISE", result)
        return 0
    if args.group == "review" and args.command == "resubmit":
        with mutation_lock():
            plan = resubmit_review_queue(args.queue)
        print(plan_summary(plan))
        return 0
    if args.group == "review" and args.command == "archive":
        with mutation_lock(args.dry_run):
            result = archive_review_plan(args.plan, args.dry_run)
        print_counts("REVIEW ARCHIVE", result)
        return 0
    if args.group == "review" and args.command == "publish":
        with mutation_lock(args.dry_run):
            result = publish_objects(
                args.source,
                args.chapter,
                args.dry_run,
                args.confirm,
            )
        print_counts("REVIEW PUBLISH", result)
        return 0
    if args.group == "review" and args.command == "rollback":
        with mutation_lock(args.dry_run):
            result = rollback_review_event(
                args.event_id,
                args.dry_run,
                args.confirm,
            )
        print_counts("REVIEW ROLLBACK", result)
        return 0
    if args.group == "review" and args.command == "dispatch" and args.dry_run:
        counts = dispatch_review_plan(
            None, args.plan, args.batches, True, args.reviewer_id
        )  # type: ignore[arg-type]
        print_counts("REVIEW DISPATCH DRY RUN", counts)
        return 1 if counts["failed"] or counts["blocked"] else 0
    if args.group == "review" and args.command == "cancel" and args.dry_run:
        with mutation_lock(True):
            counts = cancel_review_plan(None, args.plan, True, False)
        print_counts("REVIEW CANCEL DRY RUN", counts)
        return 0

    if args.group == "validate" and args.command == "local":
        with mutation_lock(not args.fix):
            return local_check(None, None, args.directory, args.limit, args.fix)

    client = create_review_client()
    if args.group == "sync":
        return schema_summary(client)

    if args.group == "review":
        if args.command == "trial-approve":
            with mutation_lock():
                counts = trial_approve_review_plan(
                    client,
                    args.plan,
                    args.batches,
                    args.reviewer_id,
                    False,
                    args.confirm_trial,
                )
            print_counts("TRIAL APPROVAL", counts)
            return 0
        if args.command == "cancel":
            with mutation_lock(args.dry_run):
                counts = cancel_review_plan(
                    client,
                    args.plan,
                    args.dry_run,
                    args.confirm,
                )
            print_counts("REVIEW CANCEL", counts)
            return 0
        if args.command == "dispatch":
            with mutation_lock():
                counts = dispatch_review_plan(
                    client, args.plan, args.batches, False, args.reviewer_id
                )
            print_counts("REVIEW DISPATCH", counts)
            return 1 if counts["failed"] or counts["blocked"] else 0
        if args.command == "refresh":
            with mutation_lock():
                counts = refresh_reviews(
                    client,
                    args.plan,
                    args.batches,
                    args.apply,
                    args.reviewer_id,
                )
            print_counts("REVIEW REFRESH", counts)
            return 1 if counts["conflicts"] else 0
        if args.command == "finalize":
            with mutation_lock():
                counts = refresh_reviews(
                    client,
                    args.plan,
                    args.batches,
                    True,
                    args.reviewer_id,
                )
            print_counts("REVIEW FINALIZE", counts)
            return 1 if counts["conflicts"] or counts["incomplete"] else 0
        if args.command == "compact":
            if not args.dry_run and not args.confirm:
                raise ReviewWorkflowError(
                    "Run compact with --dry-run first, then use --confirm to delete archived rows."
                )
            with mutation_lock(args.dry_run):
                counts = compact_review_queue(
                    client,
                    args.keep_completed_batches,
                    args.dry_run,
                    args.confirm,
                    args.completed_retention_days,
                    args.model_run_retention_days,
                )
            print_counts(
                "REVIEW COMPACT DRY RUN" if args.dry_run else "REVIEW COMPACT",
                counts,
            )
            return 0
        with mutation_lock():
            counts = apply_review_decisions(
                client,
                args.plan,
                args.batches,
                args.reviewer_id,
            )
        print_counts("REVIEW APPLY", counts)
        return 1 if counts["conflicts"] else 0

    if args.command == "schema":
        failures, _ = schema_check(client)
        return 1 if failures else 0
    return 0


def main() -> None:
    parser = build_parser()
    try:
        raise SystemExit(run(parser.parse_args()))
    except (LarkError, RuntimeError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
