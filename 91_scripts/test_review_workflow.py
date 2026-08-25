import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import review_workflow
import sync_feishu
from review_workflow import (
    _queue_id,
    _apply_b11_decision,
    archive_review_plan,
    apply_review_decisions,
    compact_review_queue,
    create_b11_review_plan,
    create_review_plan,
    dispatch_review_plan,
    refresh_reviews,
)
from sync_feishu import LiveField
from vault_io import content_hash, read_note, snapshot_files, write_note


class FakeClient:
    def __init__(self, remote_rows=None):
        self.remote_rows = remote_rows or []
        self.batch_updates = []
        self.upserts = []
        self.batch_creates = []
        self.deletes = []

    def fields(self, spec):
        field_names = {
            "review_queue": {
                "queue_id", "review_status", "object_type", "object_title", "object_id",
                "content_preview", "detail_payload", "machine_review_notes",
                "machine_review_status", "machine_review_confidence", "machine_review_model",
                "machine_review_date", "priority", "assignment_status", "review_round",
                "assignee", "assignment_date",
                "pipeline_stage", "data_layer", "source_path", "batch_id",
                "content_version", "content_hash", "pushed_at", "sync_status",
                "local_apply_status", "applied_at",
            },
            "review_batch": {
                "batch_id", "batch_type", "object_type", "data_layer", "pipeline_stage",
                "chapter_id", "depends_on_batch_id", "operator", "total_count",
                "approved_count", "rejected_count", "needs_revision_count",
                "fail_count", "success_count",
                "status", "started_at", "notes", "reviewer",
                "review_plan_id", "evidence_snapshot_id",
            },
        }.get(spec.record_type, set())
        return {
            name: LiveField(
                name,
                "user" if name in {"reviewer", "assignee"} else "text",
                frozenset(),
                "",
                "脚本",
            )
            for name in field_names
        }

    def record_list(self, spec, field_names=None, filter_json=None):
        return self.remote_rows

    def batch_update(self, spec, record_ids, patch):
        self.batch_updates.append((spec.record_type, record_ids, patch))
        return {"ok": True}

    def record_upsert(self, spec, fields, record_id=""):
        self.upserts.append((spec.record_type, record_id, fields))
        return {"data": {"record": {"record_id": record_id or "rec_new"}}}

    def batch_create(self, spec, fields, rows):
        self.batch_creates.append((spec.record_type, fields, rows))
        return {
            "data": {
                "record_id_list": [
                    f"rec_created_{index}" for index, _row in enumerate(rows, 1)
                ]
            }
        }

    def record_delete(self, spec, record_ids):
        self.deletes.append((spec.record_type, record_ids))
        return {"ok": True, "record_ids": record_ids}


class StageStructureTests(unittest.TestCase):
    def test_b3_uses_segment_and_b5_requires_approved_corpus_binding(self):
        index = {
            "rejected_segments": set(),
            "approved_segments": {"seg_1"},
            "invalid_corpus_from_segment": set(),
            "invalid_corpus": set(),
            "approved_corpus": {"cseg_1"},
            "invalid_elements_b3": set(),
            "invalid_elements_b5": set(),
            "approved_elements_b5": set(),
            "invalid_entities": set(),
            "approved_entities": set(),
        }
        draft = {
            "type": "element",
            "segment_id": "[[seg_1]]",
            "corpus_segment_id": "",
            "review_status": "approved",
        }
        self.assertTrue(
            review_workflow._eligible_stage_object(
                "B3_element_draft", draft, index
            )
        )
        self.assertFalse(
            review_workflow._eligible_stage_object(
                "B5_element_bind", draft, index
            )
        )
        draft["corpus_segment_id"] = "[[cseg_1]]"
        self.assertTrue(
            review_workflow._eligible_stage_object(
                "B5_element_bind", draft, index
            )
        )

    def test_b7_requires_two_approved_entities_and_approved_b5_source_element(self):
        index = {
            "approved_entities": {"ent_a", "ent_b"},
            "approved_elements_b5": {"el_action"},
            "element_chapters": {"el_action": "ch_1"},
            "entity_chapters": {"ent_a": {"ch_1"}, "ent_b": {"ch_1"}},
        }
        relation = {
            "from_entity_id": "[[ent_a]]",
            "to_entity_id": "[[ent_b]]",
            "source_element_id": "[[el_action]]",
            "action_predicate": "擊",
            "relation_type": "antagonism",
        }
        self.assertTrue(review_workflow._eligible_stage_object("B7_relation", relation, index))
        relation["source_element_id"] = ""
        self.assertFalse(review_workflow._eligible_stage_object("B7_relation", relation, index))
        relation["source_element_id"] = "[[el_action]]"
        relation["to_entity_id"] = "[[ent_unapproved]]"
        self.assertFalse(review_workflow._eligible_stage_object("B7_relation", relation, index))

    def test_b7_rejects_cross_chapter_entity_endpoint(self):
        index = {
            "approved_entities": {"ent_a", "ent_b"},
            "approved_elements_b5": {"el_action"},
            "element_chapters": {"el_action": "ch_1"},
            "entity_chapters": {"ent_a": {"ch_1"}, "ent_b": {"ch_2"}},
        }
        relation = {
            "from_entity_id": "[[ent_a]]", "to_entity_id": "[[ent_b]]",
            "source_element_id": "[[el_action]]", "action_predicate": "擊",
            "relation_type": "antagonism",
        }
        self.assertFalse(review_workflow._eligible_stage_object("B7_relation", relation, index))

class ReviewWorkflowTests(unittest.TestCase):
    def test_archive_requires_local_apply_or_explicit_cancel(self):
        with patch.object(review_workflow, "read_plan", return_value={"state": "review_completed"}):
            with self.assertRaisesRegex(
                review_workflow.ReviewWorkflowError,
                "apply pulled review decisions first",
            ):
                archive_review_plan("RP_WAITING", dry_run=True)

        for state in ("applied", "cancelled"):
            with self.subTest(state=state), patch.object(
                review_workflow, "read_plan", return_value={"state": state}
            ):
                self.assertEqual(
                    archive_review_plan(f"RP_{state}", dry_run=True),
                    {"archived_plans": 1},
                )

    def test_downstream_plan_excludes_objects_with_rejected_upstream_segment(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            for segment_id, status in (("SEG_BAD", "rejected"), ("SEG_OK", "approved")):
                write_note(
                    root / "04_segment" / f"{segment_id}.md",
                    {
                        "type": "segment",
                        "segment_id": segment_id,
                        "review_status": status,
                    },
                    segment_id,
                )
            for corpus_id, segment_id in (("COR_BAD", "SEG_BAD"), ("COR_OK", "SEG_OK")):
                write_note(
                    root / "05_corpus_segment" / f"{corpus_id}.md",
                    {
                        "type": "corpus_segment",
                        "corpus_segment_id": corpus_id,
                        "segment_id": f"[[{segment_id}]]",
                        "review_status": "draft_ai",
                    },
                    corpus_id,
                )
            with (
                patch.object(review_workflow, "VAULT_ROOT", root),
                patch.object(review_workflow, "ensure_layout", lambda: []),
                patch.object(
                    review_workflow,
                    "source_context",
                    lambda path, fields: ("", "", "", "", ""),
                ),
            ):
                plan = review_workflow.create_review_plan(
                    "B4_corpus_segment",
                    persist=False,
                )
            selected = [
                row["object_id"]
                for batch in plan["batches"]
                for row in batch["objects"]
            ]
            self.assertEqual(selected, ["COR_OK"])

    def test_stage_gate_validation_invalidates_changed_scope_and_downstream(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            control = root / ".gigahistoria"
            object_path = root / "04_segment" / "src_test" / "chapter_test" / "seg.md"
            write_note(
                object_path,
                {
                    "type": "segment",
                    "segment_id": "SEG_TEST",
                    "source_id": "SRC_TEST",
                    "chapter_id": "CH_TEST",
                    "review_status": "approved",
                },
                "original",
            )
            context = lambda path, fields: (
                str(fields.get("source_id", "")),
                str(fields.get("source_id", "")),
                str(fields.get("chapter_id", "")),
                str(fields.get("chapter_id", "")),
                "",
            )
            with (
                patch.object(review_workflow, "VAULT_ROOT", root),
                patch.object(review_workflow, "CONTROL_ROOT", control),
                patch.object(review_workflow, "source_context", context),
            ):
                objects = review_workflow._completed_scope_object_rows(
                    "B2_segment", "CH_TEST", "SRC_TEST", "CH_TEST"
                )
                snapshot_hash = review_workflow.sha256_text(
                    json.dumps(objects, ensure_ascii=False, sort_keys=True)
                )
                review_workflow._write_stage_gate(
                    {
                        "stage": "B2_segment",
                        "chapter_id": "CH_TEST",
                        "source": "SRC_TEST",
                        "chapter": "CH_TEST",
                        "state": "completed",
                        "objects": objects,
                        "snapshot_hash": snapshot_hash,
                    }
                )
                review_workflow._write_stage_gate(
                    {
                        "stage": "B3_element_draft",
                        "chapter_id": "CH_TEST",
                        "state": "completed",
                        "objects": [],
                        "snapshot_hash": "downstream",
                    }
                )
                fields, _ = read_note(object_path)
                write_note(object_path, fields, "changed")
                preview_gate = review_workflow.validate_stage_gate(
                    "CH_TEST", "B2_segment", persist=False
                )
                stored_before = review_workflow.read_stage_gate(
                    "CH_TEST", "B2_segment"
                )
                gate = review_workflow.validate_stage_gate(
                    "CH_TEST", "B2_segment"
                )
                downstream = review_workflow.read_stage_gate(
                    "CH_TEST", "B3_element_draft"
                )
            self.assertEqual(preview_gate["state"], "invalidated")
            self.assertEqual(stored_before["state"], "completed")
            self.assertEqual(gate["state"], "invalidated")
            self.assertEqual(downstream["state"], "invalidated")
            self.assertTrue(str(gate["invalidated_by_event_id"]).startswith("STALE_"))

    def test_rollback_invalidates_current_and_downstream_stage_gates(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            control = root / ".gigahistoria"
            object_path = root / "04_segment" / "seg_test.md"
            write_note(
                object_path,
                {"type": "segment", "segment_id": "SEG_TEST"},
                "before",
            )
            snapshot_path = control / "transactions" / "REV_TEST.json"
            snapshot_files(root, [object_path], snapshot_path)
            history_path = control / "review_history" / "segment" / "SEG_TEST.ndjson"
            history_path.parent.mkdir(parents=True)
            history_path.write_text(
                json.dumps(
                    {
                        "review_event_id": "REV_TEST",
                        "pipeline_stage": "B2_segment",
                        "chapter_id": "CH_TEST",
                        "source_path": "",
                        "transaction_snapshot": snapshot_path.relative_to(root).as_posix(),
                    }
                ) + "\n",
                encoding="utf-8",
            )
            for stage in ("B1_chapter", "B2_segment", "B3_element_draft"):
                path = control / "stage_states" / "CH_TEST" / f"{stage}.json"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(
                    json.dumps(
                        {
                            "stage": stage,
                            "chapter_id": "CH_TEST",
                            "state": "completed",
                        }
                    ),
                    encoding="utf-8",
                )
            with (
                patch.object(review_workflow, "VAULT_ROOT", root),
                patch.object(review_workflow, "CONTROL_ROOT", control),
            ):
                result = review_workflow.rollback_review_event(
                    "REV_TEST",
                    confirm=True,
                )
                b1 = review_workflow.read_stage_gate("CH_TEST", "B1_chapter")
                b2 = review_workflow.read_stage_gate("CH_TEST", "B2_segment")
                b3 = review_workflow.read_stage_gate("CH_TEST", "B3_element_draft")
            self.assertEqual(result["invalidated_gates"], 2)
            self.assertEqual(b1["state"], "completed")
            self.assertEqual(b2["state"], "invalidated")
            self.assertEqual(b3["state"], "invalidated")
            self.assertEqual(b2["invalidated_by_event_id"], "REV_TEST")

    def test_revision_requires_a_real_business_content_change(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            object_path = root / "04_segment" / "seg_test.md"
            queue_path = (
                root / "13_review" / "review_queue" / "B2_segment"
                / "RB_TEST" / "RQ_TEST.md"
            )
            write_note(
                object_path,
                {
                    "type": "segment",
                    "segment_id": "SEG_TEST",
                    "normalized_text": "原内容",
                    "review_status": "needs_revision",
                    "content_version": "1",
                },
                "正文",
            )
            write_note(
                queue_path,
                {
                    "type": "review_queue",
                    "queue_id": "RQ_TEST",
                    "source_path": object_path.relative_to(root).as_posix(),
                    "pipeline_stage": "B2_segment",
                    "applied_decision": "needs_revision",
                },
                "queue",
            )
            with (
                patch.object(review_workflow, "VAULT_ROOT", root),
                patch.object(review_workflow, "CONTROL_ROOT", root / ".gigahistoria"),
                self.assertRaisesRegex(
                    review_workflow.ReviewWorkflowError,
                    "must change",
                ),
            ):
                review_workflow.revise_review_queue(
                    "RQ_TEST",
                    "只写说明不算修订",
                    {"normalized_text": "原内容"},
                    "正文",
                    True,
                )

    def test_revision_updates_business_content_and_version_atomically(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            object_path = root / "04_segment" / "seg_test.md"
            queue_path = (
                root / "13_review" / "review_queue" / "B2_segment"
                / "RB_TEST" / "RQ_TEST.md"
            )
            write_note(
                object_path,
                {
                    "type": "segment",
                    "segment_id": "SEG_TEST",
                    "normalized_text": "原内容",
                    "review_status": "needs_revision",
                    "content_version": "1",
                },
                "正文",
            )
            write_note(
                queue_path,
                {
                    "type": "review_queue",
                    "queue_id": "RQ_TEST",
                    "source_path": object_path.relative_to(root).as_posix(),
                    "pipeline_stage": "B2_segment",
                    "applied_decision": "needs_revision",
                },
                "queue",
            )
            with (
                patch.object(review_workflow, "VAULT_ROOT", root),
                patch.object(review_workflow, "CONTROL_ROOT", root / ".gigahistoria"),
            ):
                result = review_workflow.revise_review_queue(
                    "RQ_TEST",
                    "修正段落文本",
                    {"normalized_text": "修订内容"},
                    "修订正文",
                )
            fields, body = read_note(object_path)
            queue_fields, _ = read_note(queue_path)
            self.assertEqual(result["changed_fields"], ["normalized_text"])
            self.assertTrue(result["body_changed"])
            self.assertEqual(fields["normalized_text"], "修订内容")
            self.assertEqual(body, "修订正文")
            self.assertEqual(fields["review_status"], "revised")
            self.assertEqual(str(fields["content_version"]), "2")
            self.assertEqual(queue_fields["review_sync_status"], "revised")
            self.assertNotEqual(
                queue_fields["revision_before_hash"],
                queue_fields["revision_after_hash"],
            )

    def test_partial_plan_does_not_complete_full_stage_gate(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            object_root = root / "04_segment" / "src_test" / "chapter_test"
            first_path = object_root / "seg_1.md"
            second_path = object_root / "seg_2.md"
            common = {
                "type": "segment",
                "source_id": "SRC_TEST",
                "chapter_id": "CH_TEST",
                "content_version": "1",
            }
            write_note(
                first_path,
                {**common, "segment_id": "SEG_1", "review_status": "approved"},
                "first",
            )
            write_note(
                second_path,
                {**common, "segment_id": "SEG_2", "review_status": "draft_ai"},
                "second",
            )
            first_fields, first_body = read_note(first_path)
            first_digest = content_hash(
                first_fields,
                first_body,
                review_workflow._stage_gate_hash_ignored("B2_segment"),
            )
            batch_id = "RB_PARTIAL"
            queue_path = (
                root / "13_review" / "review_queue" / "B2_segment"
                / batch_id / "RQ_1.md"
            )
            write_note(
                queue_path,
                {
                    "type": "review_queue",
                    "object_type": "segment",
                    "object_id": "SEG_1",
                    "source_path": first_path.relative_to(root).as_posix(),
                    "applied_decision": "approved",
                    "local_apply_status": "applied",
                    "applied_content_hash": first_digest,
                },
                "queue",
            )
            plan = {
                "plan_id": "RP_PARTIAL",
                "selection": {"stage": "B2_segment"},
                "batches": [
                    {
                        "batch_id": batch_id,
                        "state": "applied",
                        "chapter_id": "CH_TEST",
                        "objects": [
                            {
                                "source_name": "SRC_TEST",
                                "chapter_title": "CH_TEST",
                            }
                        ],
                    }
                ],
            }
            written: list[dict] = []
            with (
                patch.object(review_workflow, "VAULT_ROOT", root),
                patch.object(
                    review_workflow,
                    "source_context",
                    lambda path, fields: (
                        str(fields.get("source_id", "")),
                        str(fields.get("source_id", "")),
                        str(fields.get("chapter_id", "")),
                        str(fields.get("chapter_id", "")),
                        "",
                    ),
                ),
                patch.object(
                    review_workflow,
                    "_write_stage_gate",
                    lambda payload: written.append(payload),
                ),
            ):
                count = review_workflow._write_completed_stage_gates(plan)
                self.assertEqual(count, 0)
                self.assertEqual(written, [])

                fields, body = read_note(second_path)
                fields["review_status"] = "rejected"
                write_note(second_path, fields, body)
                second_digest = content_hash(
                    fields,
                    body,
                    review_workflow._stage_gate_hash_ignored("B2_segment"),
                )
                write_note(
                    root / "13_review" / "review_queue" / "B2_segment"
                    / "RB_OTHER" / "RQ_2.md",
                    {
                        "type": "review_queue",
                        "object_type": "segment",
                        "object_id": "SEG_2",
                        "source_path": second_path.relative_to(root).as_posix(),
                        "applied_decision": "rejected",
                        "local_apply_status": "applied",
                        "applied_content_hash": second_digest,
                    },
                    "queue",
                )
                count = review_workflow._write_completed_stage_gates(plan)

            self.assertEqual(count, 1)
            self.assertEqual(len(written[0]["objects"]), 2)
            self.assertEqual(
                {row["decision"] for row in written[0]["objects"]},
                {"approved", "rejected"},
            )

    def test_b4_gate_hash_ignores_b9_writeback_fields(self):
        fields = {
            "type": "corpus_segment",
            "corpus_segment_id": "COR_TEST",
            "original_text": "same text",
            "content_version": "1",
        }
        before = content_hash(
            fields,
            "body",
            review_workflow._stage_gate_hash_ignored("B4_corpus_segment"),
        )
        fields.update(
            {
                "active_assessment_id": "[[CON_TEST]]",
                "final_confidence": 0.9,
                "content_version": "2",
            }
        )
        after = content_hash(
            fields,
            "body",
            review_workflow._stage_gate_hash_ignored("B4_corpus_segment"),
        )
        self.assertEqual(before, after)

    def test_stage_waiver_cannot_overwrite_a_terminal_gate(self):
        with (
            patch.object(
                review_workflow,
                "read_stage_gate",
                return_value={"state": "not_applicable"},
            ),
            self.assertRaisesRegex(review_workflow.ReviewWorkflowError, "already complete"),
        ):
            review_workflow.waive_stage(
                "B11_cross_chapter_merge", "CH_TEST", "重复登记"
            )

    def test_review_event_cannot_be_rolled_back_twice(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            rollback_path = root / "review_history" / "rollbacks.ndjson"
            rollback_path.parent.mkdir(parents=True)
            rollback_path.write_text(
                json.dumps({"review_event_id": "REV_TEST"}) + "\n",
                encoding="utf-8",
            )
            with (
                patch.object(review_workflow, "CONTROL_ROOT", root),
                self.assertRaisesRegex(review_workflow.ReviewWorkflowError, "already rolled back"),
            ):
                review_workflow.rollback_review_event("REV_TEST", dry_run=True)

    def test_batch_evidence_snapshot_is_extracted_from_review_objects(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            path = root / "08_evidence" / "ev_test.md"
            write_note(
                path,
                {"type": "evidence", "evidence_id": "ev_test"},
                "- CoverageSnapshot: ECS_TEST123",
            )
            batch = {
                "objects": [
                    {"source_path": path.relative_to(root).as_posix()}
                ]
            }
            with patch.object(review_workflow, "VAULT_ROOT", root):
                snapshot_id = review_workflow._batch_evidence_snapshot_id(batch)
            self.assertEqual(snapshot_id, "ECS_TEST123")

    def test_batch_evidence_snapshot_rejects_mixed_snapshots(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            objects = []
            for index, snapshot_id in enumerate(("ECS_FIRST", "ECS_SECOND"), 1):
                path = root / "08_evidence" / f"ev_{index}.md"
                write_note(
                    path,
                    {"type": "evidence", "evidence_id": f"ev_{index}"},
                    f"- CoverageSnapshot: {snapshot_id}",
                )
                objects.append(
                    {"source_path": path.relative_to(root).as_posix()}
                )
            with (
                patch.object(review_workflow, "VAULT_ROOT", root),
                self.assertRaises(review_workflow.ReviewWorkflowError),
            ):
                review_workflow._batch_evidence_snapshot_id(
                    {"objects": objects}
                )

    def test_dependencies_use_only_latest_previous_stage_plan(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            batch_root = root / "13_review" / "review_batch" / "202607" / "B1_chapter"
            for batch_id, plan_id, started_at, status in (
                ("RB_OLD", "RP_OLD", "2026-07-18 10:00:00", "running"),
                ("RB_NEW", "RP_NEW", "2026-07-19 10:00:00", "completed"),
            ):
                write_note(
                    batch_root / f"{batch_id}.md",
                    {
                        "type": "review_batch",
                        "batch_id": batch_id,
                        "review_plan_id": plan_id,
                        "pipeline_stage": "B1_chapter",
                        "chapter_id": "ch_1",
                        "started_at": started_at,
                        "status": status,
                    },
                    batch_id,
                )
            with patch.object(review_workflow, "VAULT_ROOT", root):
                dependencies = review_workflow._local_dependencies(
                    "B2_segment",
                    "ch_1",
                )
            self.assertEqual(dependencies, ["RB_NEW"])

    def test_plan_is_local_and_splits_at_requested_size(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            for index in range(5):
                write_note(
                    root / "11_term" / f"term_{index}.md",
                    {
                        "type": "term",
                        "term_id": "",
                        "canonical_zh": f"术语{index}",
                        "review_status": "draft_ai",
                        "content_version": "1",
                    },
                    "正文",
                )
            plan_path = root / "plans" / "plan.json"
            with (
                patch.object(review_workflow, "VAULT_ROOT", root),
                patch.object(sync_feishu, "VAULT_ROOT", root),
                patch.object(review_workflow, "ensure_layout", lambda: []),
                patch.object(review_workflow, "review_plan_path", lambda _plan_id: plan_path),
                patch.object(
                    review_workflow,
                    "source_context",
                    lambda path, fields: ("", "", "", "", ""),
                ),
            ):
                plan = create_review_plan("B10_term", batch_size=2)
            self.assertEqual(plan["object_count"], 5)
            self.assertEqual([len(batch["objects"]) for batch in plan["batches"]], [2, 2, 1])
            self.assertEqual(plan["state"], "planned")
            self.assertTrue(plan_path.exists())

    def test_b11_plan_uses_explicit_candidates_without_entity_schema_changes(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            for entity_id, name in (("PER_HAN_A", "项羽"), ("PER_HAN_B", "项籍")):
                write_note(
                    root / "07_entity" / "person" / f"ent_{entity_id.lower()}.md",
                    {
                        "type": "entity",
                        "entity_id": entity_id,
                        "canonical_name": name,
                        "entity_type": "person",
                        "disambiguation_note": "",
                        "review_status": "approved",
                        "content_version": "1",
                        "feishu_record_id": f"rec_{entity_id}",
                    },
                    name,
                )
            candidate_file = root / "candidates.json"
            candidate_file.write_text(
                json.dumps(
                    [
                        {
                            "proposed_survivor_id": "PER_HAN_A",
                            "member_entity_ids": ["PER_HAN_A", "PER_HAN_B"],
                            "member_chapter_ids": ["ch_0007", "ch_0008"],
                            "match_signals": ["别名与年代一致"],
                            "conflicts": [],
                        }
                    ],
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            plan_path = root / "RP_B11.json"
            control = root / ".gigahistoria"
            with (
                patch.object(review_workflow, "VAULT_ROOT", root),
                patch.object(review_workflow, "CONTROL_ROOT", control),
                patch.object(review_workflow, "ensure_layout", lambda: []),
                patch.object(review_workflow, "review_plan_path", lambda _plan_id: plan_path),
            ):
                for chapter_id in ("ch_0007", "ch_0008"):
                    review_workflow._write_stage_gate(
                        {
                            "stage": "B11_cross_chapter_merge",
                            "chapter_id": chapter_id,
                            "state": "not_applicable",
                        }
                    )
                    review_workflow._write_stage_gate(
                        {
                            "stage": "P1_package_delivery",
                            "chapter_id": chapter_id,
                            "state": "completed",
                        }
                    )
                plan = create_b11_review_plan(
                    candidate_file,
                    dependencies=["RB_CH0007_B10_001", "RB_CH0008_B10_001"],
                )
                b11_gate = review_workflow.read_stage_gate(
                    "ch_0007", "B11_cross_chapter_merge"
                )
                p1_gate = review_workflow.read_stage_gate(
                    "ch_0008", "P1_package_delivery"
                )
            payload = plan["batches"][0]["objects"][0]["candidate_payload"]
            self.assertEqual(plan["selection"]["stage"], "B11_cross_chapter_merge")
            self.assertEqual(payload["proposed_survivor_id"], "PER_HAN_A")
            self.assertNotIn("merged_into_id", payload)
            self.assertEqual(
                plan["batches"][0]["depends_on_batch_id"],
                ["RB_CH0007_B10_001", "RB_CH0008_B10_001"],
            )
            self.assertEqual(b11_gate["state"], "invalidated")
            self.assertEqual(p1_gate["state"], "invalidated")

    def test_b11_apply_uses_redirect_note_and_rebinds_existing_fields(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            entity_a = root / "07_entity" / "person" / "ent_per_han_a.md"
            entity_b = root / "07_entity" / "person" / "ent_per_han_b.md"
            write_note(
                entity_a,
                {
                    "type": "entity",
                    "entity_id": "PER_HAN_A",
                    "canonical_name": "项羽",
                    "aliases": "",
                    "entity_type": "person",
                    "disambiguation_note": "",
                    "element_ids": ["[[el_a]]"],
                    "content_version": "1",
                    "feishu_record_id": "rec_entity_a",
                },
                "项羽",
            )
            write_note(
                entity_b,
                {
                    "type": "entity",
                    "entity_id": "PER_HAN_B",
                    "canonical_name": "项籍",
                    "aliases": "",
                    "entity_type": "person",
                    "disambiguation_note": "",
                    "element_ids": ["[[el_b]]"],
                    "content_version": "1",
                    "feishu_record_id": "rec_entity_b",
                },
                "项籍",
            )
            element_path = root / "06_element" / "src" / "ch" / "part_0001" / "el.md"
            write_note(
                element_path,
                {
                    "type": "element",
                    "entity_id": "[[ent_per_han_b]]",
                    "feishu_record_id": "rec_element",
                },
                "项籍",
            )
            package_path = root / "12_package_manifest" / "event_package" / "pkg.md"
            write_note(
                package_path,
                {
                    "type": "package_manifest",
                    "status": "draft",
                    "entity_ids": "PER_HAN_A,PER_HAN_B",
                    "content_version": "1",
                    "feishu_record_id": "rec_package",
                },
                "包",
            )
            queue_fields = {
                "queue_id": "RQ_B11_TEST",
                "detail_payload": json.dumps(
                    {
                        "proposed_survivor_id": "PER_HAN_A",
                        "member_entity_ids": ["PER_HAN_A", "PER_HAN_B"],
                    },
                    ensure_ascii=False,
                ),
            }
            client = FakeClient()
            with (
                patch.object(review_workflow, "VAULT_ROOT", root),
                patch.object(review_workflow, "CONTROL_ROOT", root / ".gigahistoria"),
            ):
                applied, conflicts = _apply_b11_decision(
                    client, queue_fields, "approved"
                )
            updated_a, _ = read_note(entity_a)
            updated_b, _ = read_note(entity_b)
            updated_element, _ = read_note(element_path)
            updated_package, _ = read_note(package_path)
            self.assertEqual((applied, conflicts), (1, 0))
            self.assertEqual(updated_a["element_ids"], ["[[el_a]]", "[[el_b]]"])
            self.assertEqual(updated_b["element_ids"], [])
            self.assertIn("项籍", updated_a["aliases"])
            self.assertIn("B11_REDIRECT=PER_HAN_A", updated_b["disambiguation_note"])
            self.assertEqual(updated_element["entity_id"], "[[ent_per_han_a]]")
            self.assertEqual(updated_package["entity_ids"], "PER_HAN_A")
            self.assertNotIn("merged_into_id", updated_b)
            aliases = json.loads(
                (root / ".gigahistoria" / "id_registry" / "aliases.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(aliases["aliases"]["PER_HAN_B"], "PER_HAN_A")
            self.assertEqual(client.upserts, [])

    def test_apply_writes_approved_status_and_history_locally_only(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            object_path = root / "05_corpus_segment" / "src" / "chapter" / "part_0001" / "cseg.md"
            object_fields = {
                "type": "corpus_segment",
                "corpus_segment_id": "",
                "original_text": "项羽乃西渡河。",
                "review_status": "draft_ai",
                "content_version": "1",
                "feishu_record_id": "rec_object",
            }
            write_note(object_path, object_fields, "正文")
            persisted_fields, persisted_body = read_note(object_path)
            digest = content_hash(
                persisted_fields,
                persisted_body,
                review_workflow.REVIEW_HASH_IGNORED,
            )
            batch_id = "RB_TEST"
            queue_path = (
                root
                / "13_review"
                / "review_queue"
                / "B4_corpus_segment"
                / batch_id
                / "RQ_TEST.md"
            )
            write_note(
                queue_path,
                {
                    "type": "review_queue",
                    "queue_id": "RQ_TEST",
                    "object_type": "corpus_segment",
                    "object_id": "cseg_local_001",
                    "source_path": object_path.relative_to(root).as_posix(),
                    "content_hash": digest,
                    "content_version": "1",
                    "detail_payload": "{\"original_text\":\"项羽乃西渡河。\"}",
                    "batch_id": batch_id,
                    "review_round": 1,
                    "human_decision": "approved",
                    "review_comments": "核对无误",
                    "feishu_record_id": "rec_queue",
                },
                "审核",
            )
            plan = {
                "plan_id": "RP_TEST",
                "selection": {"stage": "B4_corpus_segment"},
                "batches": [{"index": 1, "batch_id": batch_id}],
            }
            plan_path = root / "RP_TEST.json"
            plan_path.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
            client = FakeClient()
            with (
                patch.object(review_workflow, "VAULT_ROOT", root),
                patch.object(sync_feishu, "VAULT_ROOT", root),
                patch.object(review_workflow, "CONTROL_ROOT", root / ".gigahistoria"),
                patch.object(review_workflow, "review_plan_path", lambda _plan_id: plan_path),
            ):
                counts = apply_review_decisions(client, "RP_TEST")
            updated, _ = read_note(object_path)
            self.assertEqual(counts["applied"], 1)
            self.assertEqual(updated["review_status"], "approved")
            self.assertEqual(len(client.batch_updates), 1)
            self.assertEqual(
                client.batch_updates[0][2]["local_apply_status"],
                "applied",
            )
            self.assertTrue(client.batch_updates[0][2]["applied_at"])
            history = (
                root
                / ".gigahistoria"
                / "review_history"
                / "corpus_segment"
                / "cseg_local_001.ndjson"
            )
            latest = (
                root
                / ".gigahistoria"
                / "review_latest"
                / "corpus_segment"
                / "cseg_local_001.json"
            )
            self.assertTrue(history.exists())
            self.assertTrue(latest.exists())
            latest_event = json.loads(latest.read_text(encoding="utf-8"))
            self.assertEqual(latest_event["human_decision"], "approved")

    def test_refresh_derives_queue_and_batch_status_from_human_fields(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            batch_id = "RB_TEST"
            stage = "B4_corpus_segment"
            queue_path = root / "13_review" / "review_queue" / stage / batch_id / "RQ_TEST.md"
            write_note(
                queue_path,
                {
                    "type": "review_queue",
                    "queue_id": "RQ_TEST",
                    "review_status": "pending_review",
                    "review_comments": "",
                    "human_decision": "",
                    "feishu_record_id": "rec_queue",
                },
                "审核",
            )
            batch_path = root / "13_review" / "review_batch" / "202607" / stage / f"{batch_id}.md"
            write_note(
                batch_path,
                {
                    "type": "review_batch",
                    "batch_id": batch_id,
                    "status": "running",
                    "feishu_record_id": "rec_batch",
                },
                "批次",
            )
            plan = {
                "plan_id": "RP_TEST",
                "state": "dispatched",
                "selection": {"stage": stage},
                "batches": [
                    {
                        "index": 1,
                        "batch_id": batch_id,
                        "state": "dispatched",
                        "objects": [{"source_path": "unused"}],
                        "review_batch_record_id": "rec_batch",
                    }
                ],
            }
            plan_path = root / "RP_TEST.json"
            plan_path.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
            client = FakeClient(
                [
                    {
                        "record_id": "rec_queue",
                        "fields": {
                            "queue_id": "RQ_TEST",
                            "human_decision": "approved",
                            "review_comments": "通过",
                            "assignee": [{"id": "ou_reviewer"}],
                        },
                    }
                ]
            )
            with (
                patch.object(review_workflow, "VAULT_ROOT", root),
                patch.object(review_workflow, "CONTROL_ROOT", root / ".gigahistoria"),
                patch.object(review_workflow, "review_plan_path", lambda _plan_id: plan_path),
                patch.object(review_workflow, "ensure_layout", lambda: []),
            ):
                counts = refresh_reviews(client, "RP_TEST")
            queue_fields, _ = read_note(queue_path)
            batch_fields, _ = read_note(batch_path)
            self.assertEqual(counts["approved"], 1)
            self.assertEqual(queue_fields["review_status"], "approved")
            self.assertEqual(queue_fields["reviewer"], "ou_reviewer")
            self.assertEqual(queue_fields["assignment_status"], "completed")
            self.assertEqual(
                queue_fields["local_apply_status"],
                "decision_pulled",
            )
            self.assertTrue(queue_fields["reviewed_at"])
            self.assertEqual(batch_fields["status"], "completed")
            self.assertEqual(batch_fields["approved_count"], 1)
            self.assertEqual(batch_fields["needs_revision_count"], 0)
            saved_plan = json.loads(plan_path.read_text(encoding="utf-8"))
            self.assertTrue(saved_plan["last_pull_at"])
            self.assertEqual(saved_plan["last_pull_result"]["approved"], 1)
            self.assertEqual(saved_plan["last_pull_result"]["incomplete"], 0)
            self.assertTrue(saved_plan["batches"][0]["last_pull_at"])
            self.assertEqual(
                saved_plan["batches"][0]["last_pull_result"]["remote_records"],
                1,
            )

    def test_partial_dispatch_reuses_existing_queue_records(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            object_path = root / "05_corpus_segment" / "src" / "chapter" / "part_0001" / "cseg.md"
            write_note(
                object_path,
                {
                    "type": "corpus_segment",
                    "corpus_segment_id": "",
                    "original_text": "项羽乃西渡河。",
                    "review_status": "draft_ai",
                    "content_version": "1",
                },
                "正文",
            )
            persisted_fields, persisted_body = read_note(object_path)
            digest = content_hash(
                persisted_fields,
                persisted_body,
                review_workflow.REVIEW_HASH_IGNORED,
            )
            stage = "B4_corpus_segment"
            batch_id = "RB_TEST"
            source_path = object_path.relative_to(root).as_posix()
            queue_id = _queue_id(stage, source_path)
            queue_path = root / "queues" / f"{queue_id}.md"
            write_note(
                queue_path,
                {
                    "type": "review_queue",
                    "queue_id": queue_id,
                    "feishu_record_id": "rec_existing_queue",
                },
                "审核",
            )
            plan = {
                "plan_id": "RP_TEST",
                "state": "partial",
                "selection": {
                    "stage": stage,
                    "object_type": "corpus_segment",
                    "data_layer": "delivery",
                },
                "batches": [
                    {
                        "index": 1,
                        "batch_id": batch_id,
                        "chapter_id": "ch_1",
                        "depends_on_batch_id": [],
                        "state": "partial",
                        "started_at": "2026-07-18 10:00:00",
                        "review_batch_record_id": "rec_batch",
                        "objects": [
                            {
                                "source_path": source_path,
                                "content_hash": digest,
                                "content_version": "1",
                            }
                        ],
                    }
                ],
            }
            plan_path = root / "RP_TEST.json"
            plan_path.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
            client = FakeClient()
            with (
                patch.object(review_workflow, "VAULT_ROOT", root),
                patch.object(sync_feishu, "VAULT_ROOT", root),
                patch.object(review_workflow, "review_plan_path", lambda _plan_id: plan_path),
                patch.object(
                    review_workflow,
                    "review_queue_path",
                    lambda _stage, _batch_id, _queue_id: queue_path,
                ),
                patch.object(
                    review_workflow,
                    "review_batch_path",
                    lambda _stage, _batch_id, _created: root / "batch.md",
                ),
                patch.object(
                    review_workflow,
                    "model_run_path",
                    lambda _task, _run, _created: root / "model.md",
                ),
                patch.object(review_workflow, "ensure_layout", lambda: []),
                patch.object(
                    review_workflow,
                    "_require_previous_stage_gate",
                    lambda *args, **_kwargs: {"state": "completed"},
                ),
                patch.object(
                    review_workflow,
                    "source_context",
                    lambda path, fields: ("史记", "史记", "ch_1", "项羽本纪", 7),
                ),
            ):
                counts = dispatch_review_plan(
                    client,
                    "RP_TEST",
                    reviewer_id="ou_xyber",
                )
            self.assertEqual(counts["objects"], 1)
            self.assertEqual(client.batch_creates, [])
            queue_fields, _ = read_note(queue_path)
            self.assertEqual(queue_fields["assignee"], [{"id": "ou_xyber"}])
            self.assertEqual(queue_fields["assignment_status"], "assigned")
            self.assertEqual(queue_fields["local_apply_status"], "pending")
            self.assertTrue(
                any(
                    record_type == "review_batch"
                    and record_id == "rec_batch"
                    and fields.get("reviewer") == [{"id": "ou_xyber"}]
                    and fields.get("review_plan_id") == "RP_TEST"
                    for record_type, record_id, fields in client.upserts
                )
            )
            self.assertTrue(
                any(
                    record_type == "review_queue"
                    and record_id == "rec_existing_queue"
                    and fields.get("assignee") == [{"id": "ou_xyber"}]
                    for record_type, record_id, fields in client.upserts
                )
            )
            updated_plan = json.loads(plan_path.read_text(encoding="utf-8"))
            self.assertEqual(updated_plan["batches"][0]["state"], "dispatched")
            self.assertEqual(
                updated_plan["batches"][0]["objects"][0][
                    "previous_review_status"
                ],
                "draft_ai",
            )
            object_after, _ = read_note(object_path)
            self.assertEqual(object_after["review_status"], "pending_review")

    def test_compact_only_deletes_archived_rows_older_than_latest_batch(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            control = root / ".gigahistoria"
            for completed_at, batch_id in (
                ("2026-07-17 10:00:00", "RB_OLD"),
                ("2026-07-18 10:00:00", "RB_LATEST"),
            ):
                write_note(
                    root
                    / "13_review"
                    / "review_batch"
                    / "202607"
                    / "B1_chapter"
                    / f"{batch_id}.md",
                    {
                        "type": "review_batch",
                        "batch_id": batch_id,
                        "status": "completed",
                        "completed_at": completed_at,
                    },
                    batch_id,
                )
            for queue_id, batch_id, object_id in (
                ("RQ_OLD", "RB_OLD", "ch_old"),
                ("RQ_LATEST", "RB_LATEST", "ch_latest"),
            ):
                write_note(
                    root
                    / "13_review"
                    / "review_queue"
                    / "B1_chapter"
                    / batch_id
                    / f"{queue_id}.md",
                    {
                        "type": "review_queue",
                        "queue_id": queue_id,
                        "batch_id": batch_id,
                        "object_type": "chapter",
                        "object_id": object_id,
                        "applied_decision": "approved",
                        "history_event_id": f"REV_{queue_id}",
                    },
                    queue_id,
                )
                history = (
                    control
                    / "review_history"
                    / "chapter"
                    / f"{object_id}.ndjson"
                )
                latest = (
                    control
                    / "review_latest"
                    / "chapter"
                    / f"{object_id}.json"
                )
                history.parent.mkdir(parents=True, exist_ok=True)
                latest.parent.mkdir(parents=True, exist_ok=True)
                history.write_text("{}\n", encoding="utf-8")
                latest.write_text("{}\n", encoding="utf-8")
            client = FakeClient(
                [
                    {
                        "record_id": "rec_old",
                        "fields": {
                            "queue_id": "RQ_OLD",
                            "batch_id": "RB_OLD",
                            "review_status": "approved",
                        },
                    },
                    {
                        "record_id": "rec_latest",
                        "fields": {
                            "queue_id": "RQ_LATEST",
                            "batch_id": "RB_LATEST",
                            "review_status": "approved",
                        },
                    },
                ]
            )
            with (
                patch.object(review_workflow, "VAULT_ROOT", root),
                patch.object(review_workflow, "CONTROL_ROOT", control),
            ):
                preview = compact_review_queue(client, 1, True, False)
                result = compact_review_queue(client, 1, False, True)
            self.assertEqual(preview["candidates"], 1)
            self.assertEqual(preview["deleted"], 0)
            self.assertEqual(result["deleted"], 1)
            self.assertEqual(
                client.deletes,
                [("review_queue", ["rec_old"])],
            )


    def test_local_transaction_restores_all_files_on_failure(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            target = root / "object.md"
            target.write_text("before", encoding="utf-8")
            with (
                patch.object(review_workflow, "VAULT_ROOT", root),
                patch.object(
                    review_workflow,
                    "CONTROL_ROOT",
                    root / ".gigahistoria",
                ),
            ):
                with self.assertRaisesRegex(RuntimeError, "injected"):
                    with review_workflow._local_transaction("REV_TEST", [target]):
                        target.write_text("after", encoding="utf-8")
                        raise RuntimeError("injected")
                journal = json.loads(
                    (
                        root
                        / ".gigahistoria"
                        / "transactions"
                        / "events"
                        / "REV_TEST.json"
                    ).read_text(encoding="utf-8")
                )
            self.assertEqual(target.read_text(encoding="utf-8"), "before")
            self.assertEqual(journal["state"], "rolled_back")


if __name__ == "__main__":
    unittest.main()
