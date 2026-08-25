import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import assessment_workflow
import evidence_workflow
import generate_trial_html_report
import package_workflow
import review_workflow
import validate_assets
import sync_feishu
from assessment_workflow import generate_assessments
from evidence_workflow import (
    EvidenceWorkflowError,
    HASH_IGNORED,
    HASH_IGNORED_V1,
    build_snapshot,
    migrate_snapshot_hash_policy,
    generate_candidates,
)
from generate_semantic_assets import CorpusRecord
from review_workflow import create_review_plan
from vault_io import (
    content_hash,
    generated_write_note,
    read_note,
    restore_snapshot,
    snapshot_files,
    write_note,
)
from settings import EXPECTED_FIELD_COUNTS, LOCAL_DATA_FIELDS


class WorkflowV31Tests(unittest.TestCase):
    def test_local_evidence_validation_batches_registry_and_snapshot_checks(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            for number in range(3):
                write_note(
                    root / "08_evidence" / f"ev_{number}.md",
                    {"type": "evidence", "evidence_id": f"EV_{number}"},
                    "evidence",
                )
            snapshot_map = {f"EV_{number}": "ECS_SHARED" for number in range(3)}
            with (
                patch.object(validate_assets, "VAULT_ROOT", root),
                patch.object(
                    evidence_workflow,
                    "snapshots_for_evidence",
                    return_value=snapshot_map,
                ) as snapshots,
                patch.object(
                    evidence_workflow,
                    "validate_evidence_gate",
                    return_value=[],
                ) as validate,
            ):
                errors = validate_assets.evidence_gate_errors_by_id()
            self.assertEqual(set(errors), set(snapshot_map))
            snapshots.assert_called_once_with(list(snapshot_map))
            validate.assert_called_once_with(list(snapshot_map), snapshot_map)

    def test_evidence_gate_validates_shared_snapshot_once(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            candidate_root = Path(temp_dir)
            for number in range(3):
                (candidate_root / f"candidate_{number}.json").write_text(
                    json.dumps(
                        {
                            "evidence_id": f"ev_{number}",
                            "snapshot_id": "ECS_SHARED",
                        }
                    ),
                    encoding="utf-8",
                )
            validated: list[str] = []
            with (
                patch.object(evidence_workflow, "CANDIDATE_ROOT", candidate_root),
                patch.object(
                    evidence_workflow,
                    "read_snapshot",
                    lambda _snapshot_id: {"complete": True},
                ),
                patch.object(
                    evidence_workflow,
                    "validate_snapshot_integrity",
                    lambda snapshot_id: validated.append(snapshot_id),
                ),
            ):
                evidence_ids = ["ev_0", "ev_1", "ev_2"]
                snapshot_map = evidence_workflow.snapshots_for_evidence(evidence_ids)
                errors = evidence_workflow.validate_evidence_gate(
                    evidence_ids,
                    snapshot_map,
                )
            self.assertEqual(errors, [])
            self.assertEqual(validated, ["ECS_SHARED"])

    def test_old_snapshot_cannot_generate_evidence_candidates(self):
        with patch.object(
            evidence_workflow,
            "read_snapshot",
            lambda _snapshot_id: {"complete": True, "corpus_split_policy_version": 0},
        ):
            with self.assertRaises(EvidenceWorkflowError):
                generate_candidates("ECS_OLD", dry_run=True)

    def test_scope_corpus_gate_detects_unsplit_long_segment(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            scope_root = root / "scopes"
            snapshot_root = root / "snapshots"
            scope_root.mkdir()
            snapshot_root.mkdir()
            (scope_root / "ES_TEST.json").write_text(
                json.dumps(
                    {
                        "scope_id": "ES_TEST",
                        "target": {"source": "Source", "chapter": "Chapter"},
                        "sources": [],
                    }
                ),
                encoding="utf-8",
            )
            segment_path = root / "04_segment" / "src_test" / "ch_test_0001" / "part_0001" / "seg_1.md"
            write_note(
                segment_path,
                {
                    "type": "segment",
                    "segment_id": "seg_1",
                    "source_id": "[[src_test]]",
                    "chapter_id": "[[ch_test_0001]]",
                    "normalized_text": "甲" * 130,
                    "sequence_number": 1,
                },
                "",
            )
            corpus_path = root / "05_corpus_segment" / "src_test" / "ch_test_0001" / "part_0001" / "cseg_1.md"
            write_note(
                corpus_path,
                {
                    "type": "corpus_segment",
                    "corpus_segment_id": "cseg_1",
                    "segment_id": "[[seg_1]]",
                    "chapter_id": "[[ch_test_0001]]",
                    "original_text": "甲" * 130,
                    "sequence_number": 1,
                    "review_status": "draft_ai",
                },
                "",
            )
            with (
                patch.object(evidence_workflow, "VAULT_ROOT", root),
                patch.object(evidence_workflow, "SCOPE_ROOT", scope_root),
                patch.object(evidence_workflow, "SNAPSHOT_ROOT", snapshot_root),
                patch.object(
                    evidence_workflow,
                    "source_metadata",
                    lambda: ({"src_test": "Source"}, {}),
                ),
                patch.object(
                    evidence_workflow,
                    "chapter_metadata",
                    lambda: {"ch_test_0001": "Chapter"},
                ),
            ):
                plan = evidence_workflow._scope_corpus_prepare_plan("ES_TEST")
                self.assertEqual(plan["changed_segments"], 1)
                self.assertEqual(plan["desired_corpus_segments"], 2)
                with self.assertRaises(EvidenceWorkflowError):
                    evidence_workflow.validate_scope_corpus_prepared("ES_TEST")

    def test_trial_report_reads_review_latest_directory(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            latest = root / "review_latest" / "entity"
            latest.mkdir(parents=True)
            (latest / "entity_1.json").write_text("{}", encoding="utf-8")
            with patch.object(generate_trial_html_report, "CONTROL_ROOT", root):
                counts = generate_trial_html_report.review_history_counts()
            self.assertEqual(counts["latest_reviews"], 1)

    def test_p1_hash_ignores_only_delivery_state_fields(self):
        ignored = review_workflow._review_hash_ignored("P1_package_delivery")
        self.assertIn("status", ignored)
        self.assertIn("client_delivery_status", ignored)
        self.assertNotIn(
            "status",
            review_workflow._review_hash_ignored("B10_term"),
        )

    def test_snapshot_hash_policy_migration_verifies_and_preserves_legacy_hash(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            snapshot_root = root / "snapshots"
            note_path = root / "05_corpus_segment" / "cseg_1.md"
            original_fields = {
                "type": "corpus_segment",
                "corpus_segment_id": "cseg_1",
                "base_confidence": "B",
                "final_confidence": "B",
                "active_assessment_id": "",
            }
            write_note(note_path, original_fields, "原文")
            old_hash = content_hash(original_fields, "原文", HASH_IGNORED_V1)
            write_note(
                note_path,
                {
                    **original_fields,
                    "final_confidence": "A",
                    "active_assessment_id": "[[asm_1]]",
                },
                "原文",
            )
            snapshot_root.mkdir(parents=True)
            snapshot_path = snapshot_root / "ECS_TEST.json"
            snapshot_path.write_text(
                json.dumps(
                    {
                        "snapshot_id": "ECS_TEST",
                        "hash_policy_version": 1,
                        "records": [
                            {
                                "path": "05_corpus_segment/cseg_1.md",
                                "content_hash": old_hash,
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            with (
                patch.object(evidence_workflow, "VAULT_ROOT", root),
                patch.object(evidence_workflow, "SNAPSHOT_ROOT", snapshot_root),
            ):
                result = migrate_snapshot_hash_policy(
                    "ECS_TEST",
                    confirm=True,
                )
            migrated = json.loads(snapshot_path.read_text(encoding="utf-8"))
            self.assertEqual(result["changed"], 1)
            self.assertEqual(migrated["hash_policy_version"], 2)
            self.assertEqual(
                migrated["records"][0]["legacy_content_hash"],
                old_hash,
            )
            fields, body = read_note(note_path)
            self.assertEqual(
                migrated["records"][0]["content_hash"],
                content_hash(fields, body, HASH_IGNORED),
            )

    def test_local_contract_counts_match_field_dictionary(self):
        schemas = validate_assets.local_schemas()
        for spec in validate_assets.DATA_TABLES.values():
            self.assertEqual(
                len(schemas[spec.table_id]),
                EXPECTED_FIELD_COUNTS[spec.record_type],
            )
            self.assertEqual(
                set(schemas[spec.table_id]),
                LOCAL_DATA_FIELDS[spec.record_type],
            )

    def test_generator_refuses_to_replace_human_reviewed_content(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "object.md"
            write_note(
                path,
                {
                    "type": "segment",
                    "segment_id": "seg_1",
                    "review_status": "needs_revision",
                    "review_comments": "人工意见",
                },
                "原内容",
            )
            with self.assertRaises(RuntimeError):
                generated_write_note(
                    path,
                    {
                        "type": "segment",
                        "segment_id": "seg_1",
                        "review_status": "draft_ai",
                    },
                    "被脚本改变的内容",
                )
            fields, body = read_note(path)
            self.assertEqual(fields["review_status"], "needs_revision")
            self.assertEqual(body, "原内容")

    def test_b5_uses_an_independent_stage_status(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            write_note(
                root / "05_corpus_segment" / "cseg_1.md",
                {
                    "type": "corpus_segment",
                    "corpus_segment_id": "cseg_1",
                    "segment_id": "[[seg_1]]",
                    "review_status": "approved",
                },
                "项羽",
            )
            element_path = root / "06_element" / "element.md"
            write_note(
                element_path,
                {
                    "type": "element",
                    "element_id": "ele_1",
                    "segment_id": "[[seg_1]]",
                    "corpus_segment_id": "[[cseg_1]]",
                    "review_status": "approved",
                    "content_version": "1",
                },
                "项羽",
            )
            plan_path = root / "plan.json"
            with (
                patch.object(review_workflow, "VAULT_ROOT", root),
                patch.object(sync_feishu, "VAULT_ROOT", root),
                patch.object(review_workflow, "ensure_layout", lambda: []),
                patch.object(
                    review_workflow,
                    "review_plan_path",
                    lambda _plan_id: plan_path,
                ),
                patch.object(
                    review_workflow,
                    "source_context",
                    lambda path, fields: ("", "", "ch_1", "项羽本纪", "7"),
                ),
            ):
                plan = create_review_plan("B5_element_bind")
                fields, body = read_note(element_path)
                review_workflow._set_stage_status(
                    fields,
                    "B5_element_bind",
                    "pending_review",
                )
                write_note(element_path, fields, body)
            updated, _ = read_note(element_path)
            self.assertEqual(plan["object_count"], 1)
            self.assertEqual(updated["review_status"], "approved")
            self.assertEqual(
                json.loads(updated["stage_review_statuses"])["B5_element_bind"],
                "pending_review",
            )

    def test_evidence_snapshot_blocks_missing_required_sources(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            scope_root = root / "scopes"
            snapshot_root = root / "snapshots"
            scope_root.mkdir()
            scope_id = "ES_TEST"
            (scope_root / f"{scope_id}.json").write_text(
                json.dumps(
                    {
                        "scope_id": scope_id,
                        "target": {"source": "史记", "chapter": "项羽本纪"},
                        "sources": [],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            coverage = [
                {
                    "source": "史记集解",
                    "required": True,
                    "status": "not_indexed",
                }
            ]
            with (
                patch.object(evidence_workflow, "VAULT_ROOT", root),
                patch.object(evidence_workflow, "SCOPE_ROOT", scope_root),
                patch.object(evidence_workflow, "SNAPSHOT_ROOT", snapshot_root),
                patch.object(
                    evidence_workflow,
                    "_records_for_scope",
                    lambda scope: ([], coverage),
                ),
            ):
                with self.assertRaises(EvidenceWorkflowError):
                    build_snapshot(scope_id)

    def test_assessment_uses_only_approved_evidence_from_snapshot(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            target_path = root / "05_corpus_segment" / "target.md"
            write_note(
                target_path,
                {
                    "type": "corpus_segment",
                    "corpus_segment_id": "cseg_1",
                    "original_text": "项籍者下相人也",
                    "base_confidence": "A",
                    "active_assessment_id": "",
                },
                "正文",
            )
            target = CorpusRecord(
                target_path,
                read_note(target_path)[0],
                "正文",
                "项籍者下相人也",
                "史记",
                "项羽本纪",
                "src_han_001",
                "ch_1",
            )
            captured = []

            def capture(path, fields, body, dry_run=False, force=False):
                captured.append((path, fields, body))
                return "created"

            candidates = [
                {
                    "evidence_id": "ev_approved",
                    "target_corpus_segment_id": "cseg_1",
                    "reference_source": "汉书",
                    "score": 0.8,
                },
                {
                    "evidence_id": "ev_draft",
                    "target_corpus_segment_id": "cseg_1",
                    "reference_source": "资治通鉴",
                    "score": 0.9,
                },
            ]
            approved_path = root / "08_evidence" / "ev_approved.md"
            with (
                patch.object(assessment_workflow, "VAULT_ROOT", root),
                patch.object(
                    assessment_workflow,
                    "read_snapshot",
                    lambda snapshot_id: {
                        "snapshot_id": snapshot_id,
                        "scope_id": "ES_TEST",
                        "complete": True,
                        "records": [],
                    },
                ),
                patch.object(
                    assessment_workflow,
                    "read_scope",
                    lambda scope_id: {
                        "target": {"source": "史记", "chapter": "项羽本纪"}
                    },
                ),
                patch.object(
                    assessment_workflow,
                    "read_candidate_rows",
                    lambda snapshot_id: candidates,
                ),
                patch.object(
                    assessment_workflow,
                    "_approved_evidence",
                    lambda: {
                        "ev_approved": (
                            approved_path,
                            {"review_status": "approved"},
                        )
                    },
                ),
                patch.object(
                    assessment_workflow,
                    "_target_records",
                    lambda snapshot, scope: [target],
                ),
                patch.object(
                    assessment_workflow,
                    "generated_write_note",
                    capture,
                ),
                patch.object(
                    assessment_workflow,
                    "validate_snapshot_integrity",
                    lambda snapshot_id: {"snapshot_id": snapshot_id},
                ),
                patch.object(
                    assessment_workflow,
                    "record_output_path",
                    lambda _root_path, record, stem: root / f"{stem}.md",
                ),
            ):
                counts = generate_assessments("ECS_TEST")
            self.assertEqual(counts["assessments"], 1)
            self.assertEqual(
                captured[0][1]["supporting_evidence_ids"],
                ["[[ev_approved]]"],
            )
            self.assertIn("已审 Evidence: 1 条", captured[0][2])

    def test_transaction_snapshot_restores_modified_and_deleted_files(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            first = root / "first.md"
            second = root / "second.md"
            first.write_text("before", encoding="utf-8")
            snapshot = root / "snapshot.json"
            snapshot_files(root, [first, second], snapshot)
            first.write_text("after", encoding="utf-8")
            second.write_text("created", encoding="utf-8")
            restored = restore_snapshot(root, snapshot)
            self.assertEqual(restored, 2)
            self.assertEqual(first.read_text(encoding="utf-8"), "before")
            self.assertFalse(second.exists())

    def test_package_uses_approved_snapshot_assets(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            snapshot_id = "ECS_PACKAGE"
            corpus_path = (
                root
                / "05_corpus_segment"
                / "src_han_001"
                / "ch_0007"
                / "part_0001"
                / "cseg_1.md"
            )
            write_note(
                corpus_path,
                {
                    "type": "corpus_segment",
                    "corpus_segment_id": "cseg_1",
                    "chapter_id": "ch_0007",
                    "review_status": "approved",
                    "active_assessment_id": "[[asm_1]]",
                },
                "正文",
            )
            write_note(
                root / "08_evidence" / "ev_1.md",
                {
                    "type": "evidence",
                    "evidence_id": "ev_1",
                    "review_status": "approved",
                },
                "证据",
            )
            write_note(
                root / "09_confidence_assessment" / "asm_1.md",
                {
                    "type": "confidence_assessment",
                    "assessment_id": "asm_1",
                    "review_status": "approved",
                },
                f"CoverageSnapshot: {snapshot_id}",
            )
            candidate_root = root / "candidates"
            candidate_dir = candidate_root / snapshot_id
            candidate_dir.mkdir(parents=True)
            (candidate_dir / "candidate.json").write_text(
                json.dumps({"evidence_id": "ev_1"}),
                encoding="utf-8",
            )
            package_root = root / "12_package_manifest"
            snapshot = {
                "snapshot_id": snapshot_id,
                "scope_id": "ES_PACKAGE",
                "complete": True,
                "records": [
                    {
                        "source": "史记",
                        "chapter": "项羽本纪",
                        "path": corpus_path.relative_to(root).as_posix(),
                        "corpus_segment_id": "cseg_1",
                    }
                ],
            }
            with (
                patch.object(package_workflow, "VAULT_ROOT", root),
                patch.object(package_workflow, "PACKAGE_ROOT", package_root),
                patch.object(package_workflow, "CONTROL_ROOT", root / ".gigahistoria"),
                patch.object(
                    package_workflow,
                    "read_candidate_rows",
                    lambda value: [{"evidence_id": "ev_1"}],
                ),
                patch.object(
                    package_workflow,
                    "read_snapshot",
                    lambda value: snapshot,
                ),
                patch.object(
                    package_workflow,
                    "read_scope",
                    lambda value: {
                        "target": {"source": "史记", "chapter": "项羽本纪"}
                    },
                ),
                patch.object(
                    package_workflow,
                    "validate_snapshot_integrity",
                    lambda value: {"snapshot_id": value},
                ),
                patch.object(
                    package_workflow,
                    "require_stage_gate",
                    lambda *args, **_kwargs: {"state": "completed"},
                ),
            ):
                counts = package_workflow.generate_package(snapshot_id)
            self.assertEqual(counts["evidence"], 1)
            package_files = list(package_root.rglob("*.md"))
            self.assertEqual(len(package_files), 1)
            fields, body = read_note(package_files[0])
            self.assertEqual(fields["evidence_snapshot_id"], snapshot_id)
            self.assertEqual(fields["review_status"], "draft_ai")
            self.assertIn(f"CoverageSnapshot: {snapshot_id}", body)

    def test_package_manual_delivery_status_is_applied_from_review(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            control = root / ".gigahistoria"
            package_path = root / "12_package_manifest" / "package.md"
            write_note(
                package_path,
                {
                    "type": "package_manifest",
                    "package_id": "pkg_1",
                    "status": "reviewing",
                    "client_delivery_status": "",
                    "review_status": "pending_review",
                    "content_version": "1",
                },
                "交付包",
            )
            fields, body = read_note(package_path)
            digest = review_workflow.content_hash(
                fields,
                body,
                review_workflow._review_hash_ignored("P1_package_delivery"),
            )
            batch_id = "RB_PACKAGE"
            queue_path = (
                root
                / "13_review"
                / "review_queue"
                / "P1_package_delivery"
                / batch_id
                / "RQ_PACKAGE.md"
            )
            write_note(
                queue_path,
                {
                    "type": "review_queue",
                    "queue_id": "RQ_PACKAGE",
                    "object_type": "package_manifest",
                    "object_id": "pkg_1",
                    "source_path": package_path.relative_to(root).as_posix(),
                    "content_hash": digest,
                    "batch_id": batch_id,
                    "human_decision": "approved",
                    "review_comments": "completed: 客户交付确认",
                },
                "审核",
            )
            plan = {
                "plan_id": "RP_PACKAGE",
                "selection": {"stage": "P1_package_delivery"},
                "batches": [
                    {
                        "index": 1,
                        "batch_id": batch_id,
                        "state": "review_completed",
                    }
                ],
            }
            plan_path = root / "RP_PACKAGE.json"
            plan_path.write_text(json.dumps(plan), encoding="utf-8")
            with (
                patch.object(review_workflow, "VAULT_ROOT", root),
                patch.object(review_workflow, "CONTROL_ROOT", control),
                patch.object(
                    review_workflow,
                    "review_plan_path",
                    lambda _plan_id: plan_path,
                ),
            ):
                counts = review_workflow.apply_review_decisions(
                    object(),
                    "RP_PACKAGE",
                )
            updated, _ = read_note(package_path)
            self.assertEqual(counts["applied"], 1)
            self.assertEqual(updated["client_delivery_status"], "completed")
            self.assertEqual(updated["status"], "delivered")
            self.assertEqual(updated["review_status"], "approved")

    def test_compact_keeps_batch_when_any_queue_is_not_locally_archived(self):
        class RoutingClient:
            def __init__(self):
                self.deletes = []

            def record_list(self, spec, field_names=None, filter_json=None):
                if spec.record_type == "review_queue":
                    return [
                        {
                            "record_id": "rec_queue",
                            "fields": {
                                "queue_id": "RQ_OPEN",
                                "batch_id": "RB_OLD",
                                "review_status": "approved",
                            },
                        }
                    ]
                if spec.record_type == "review_batch":
                    return [
                        {
                            "record_id": "rec_batch",
                            "fields": {
                                "batch_id": "RB_OLD",
                                "status": "completed",
                            },
                        }
                    ]
                return []

            def record_delete(self, spec, record_ids):
                self.deletes.append((spec.record_type, record_ids))

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            write_note(
                root
                / "13_review"
                / "review_batch"
                / "202601"
                / "B1_chapter"
                / "RB_OLD.md",
                {
                    "type": "review_batch",
                    "batch_id": "RB_OLD",
                    "status": "completed",
                    "completed_at": "2026-01-01 00:00:00",
                },
                "批次",
            )
            write_note(
                root
                / "13_review"
                / "review_queue"
                / "B1_chapter"
                / "RB_OLD"
                / "RQ_OPEN.md",
                {
                    "type": "review_queue",
                    "queue_id": "RQ_OPEN",
                    "batch_id": "RB_OLD",
                    "object_type": "chapter",
                    "object_id": "ch_1",
                    "applied_decision": "approved",
                },
                "审核",
            )
            client = RoutingClient()
            with (
                patch.object(review_workflow, "VAULT_ROOT", root),
                patch.object(
                    review_workflow,
                    "CONTROL_ROOT",
                    root / ".gigahistoria",
                ),
            ):
                result = review_workflow.compact_review_queue(
                    client,
                    keep_completed_batches=0,
                    dry_run=True,
                    completed_retention_days=0,
                )
            self.assertEqual(result["unarchived"], 1)
            self.assertEqual(result["batch_candidates"], 0)
            self.assertEqual(client.deletes, [])

    def test_destructive_review_commands_require_explicit_confirmation(self):
        with self.assertRaises(review_workflow.ReviewWorkflowError):
            review_workflow.cancel_review_plan(None, "RP_UNKNOWN")
        with self.assertRaises(review_workflow.ReviewWorkflowError):
            review_workflow.publish_objects()
        with self.assertRaises(review_workflow.ReviewWorkflowError):
            review_workflow.rollback_review_event("REV_UNKNOWN")

    def test_publish_blocks_element_without_b5_approval(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            write_note(
                root / "06_element" / "element.md",
                {
                    "type": "element",
                    "element_id": "ele_1",
                    "review_status": "approved",
                },
                "项羽",
            )
            with (
                patch.object(review_workflow, "VAULT_ROOT", root),
                patch.object(
                    review_workflow,
                    "source_context",
                    lambda path, fields: (
                        "src_han_001",
                        "史记",
                        "ch_0007",
                        "项羽本纪",
                        "7",
                    ),
                ),
            ):
                with self.assertRaises(review_workflow.ReviewWorkflowError):
                    review_workflow.publish_objects(
                        "史记",
                        "项羽本纪",
                        dry_run=True,
                    )

    def test_dispatch_dry_run_does_not_modify_review_plan(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            object_path = root / "03_chapter" / "chapter.md"
            write_note(
                object_path,
                {
                    "type": "chapter",
                    "chapter_id": "ch_1",
                    "review_status": "draft_ai",
                },
                "项羽本纪",
            )
            fields, body = read_note(object_path)
            plan = {
                "plan_id": "RP_DRY",
                "state": "planned",
                "selection": {
                    "stage": "B1_chapter",
                    "object_type": "chapter",
                    "data_layer": "text",
                },
                "batches": [
                    {
                        "index": 1,
                        "batch_id": "RB_DRY",
                        "state": "planned",
                        "depends_on_batch_id": [],
                        "objects": [
                            {
                                "source_path": object_path.relative_to(root).as_posix(),
                                "content_hash": review_workflow.content_hash(
                                    fields,
                                    body,
                                    review_workflow.REVIEW_HASH_IGNORED,
                                ),
                            }
                        ],
                    }
                ],
            }
            plan_path = root / "RP_DRY.json"
            plan_path.write_text(
                json.dumps(plan, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            before = plan_path.read_bytes()
            with (
                patch.object(review_workflow, "VAULT_ROOT", root),
                patch.object(
                    review_workflow,
                    "review_plan_path",
                    lambda _plan_id: plan_path,
                ),
            ):
                result = review_workflow.dispatch_review_plan(
                    None,
                    "RP_DRY",
                    dry_run=True,
                )
            self.assertEqual(result["objects"], 1)
            self.assertEqual(plan_path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
