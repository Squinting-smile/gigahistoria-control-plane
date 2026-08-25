import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import generate_semantic_assets
import relation_ai_workflow as workflow
from element_ai_workflow import ModelResponse
from vault_io import read_note, write_note


def context():
    return {
        "text": "項羽擊劉邦",
        "approved_elements": [
            {"element_id": "el_action", "element_type": "action", "text": "擊", "entity_ref": ""},
            {"element_id": "el_a", "element_type": "person", "text": "項羽", "entity_ref": "ent_a"},
            {"element_id": "el_b", "element_type": "person", "text": "劉邦", "entity_ref": "ent_b"},
        ],
        "approved_entities": [
            {"entity_ref": "ent_a", "entity_id": "PER_A", "canonical_name": "項羽", "entity_type": "person"},
            {"entity_ref": "ent_b", "entity_id": "PER_B", "canonical_name": "劉邦", "entity_type": "person"},
        ],
    }


class RelationAIWorkflowTests(unittest.TestCase):
    def test_marker_scope_normalizes_simplified_and_traditional_titles(self):
        self.assertEqual(
            workflow._marker_path("史記", "項羽本紀"),
            workflow._marker_path("史记", "项羽本纪"),
        )

    def test_input_hash_includes_entity_alias_and_type(self):
        record = workflow.CorpusRecord(
            Path("cseg.md"), {"review_status": "approved"}, "", "項羽擊劉邦",
            "史記", "項羽本紀", "src", "ch",
        )
        elements = {"el": {"element_value": "項羽", "review_status": "approved"}}
        base = {"ent": {
            "entity_id": "PER_A", "canonical_name": "項羽", "aliases": "項籍",
            "entity_type": "person", "review_status": "approved",
        }}
        changed = {"ent": {**base["ent"], "aliases": "西楚霸王"}}
        changed_type = {"ent": {**base["ent"], "entity_type": "location"}}
        self.assertNotEqual(
            workflow._input_hash([record], elements, base),
            workflow._input_hash([record], elements, changed),
        )
        self.assertNotEqual(
            workflow._input_hash([record], elements, base),
            workflow._input_hash([record], elements, changed_type),
        )

    def test_preview_enforces_b6_gate_in_backend(self):
        record = workflow.CorpusRecord(
            Path("cseg.md"), {}, "", "甲擊乙", "史記", "項羽本紀", "src", "ch",
        )
        with (
            patch.object(workflow, "load_relation_inputs", return_value=([record], {}, {})),
            patch.object(workflow, "_require_b6_gate", side_effect=workflow.RelationAIError("blocked")),
        ):
            with self.assertRaisesRegex(workflow.RelationAIError, "blocked"):
                workflow.preview_ai_relations("史記", "項羽本紀")

    def test_hard_validator_rejects_invented_endpoints_and_false_predicates(self):
        rows = [
            {
                "from_entity_id": "ent_a", "to_entity_id": "ent_missing",
                "relation_type": "antagonism", "source_element_id": "el_action",
                "action_predicate": "擊",
            },
            {
                "from_entity_id": "ent_a", "to_entity_id": "ent_b",
                "relation_type": "antagonism", "source_element_id": "el_action",
                "action_predicate": "封",
            },
        ]
        accepted, stats = workflow.validate_relations(context(), rows)
        self.assertEqual(accepted, [])
        self.assertEqual(stats["rejected"], 2)

    def test_hard_validator_deduplicates_and_computes_confidence(self):
        row = {
            "from_entity_id": "PER_A", "to_entity_id": "PER_B",
            "relation_type": "antagonism", "source_element_id": "el_action",
            "action_predicate": "擊",
        }
        accepted, stats = workflow.validate_relations(context(), [row, row])
        self.assertEqual(len(accepted), 1)
        self.assertEqual(accepted[0].from_entity_id, "ent_a")
        self.assertEqual(accepted[0].confidence, "B")
        self.assertEqual(stats["duplicates"], 1)

    def test_hard_validator_rejects_unanchored_time(self):
        row = {
            "from_entity_id": "ent_a", "to_entity_id": "ent_b",
            "relation_type": "antagonism", "source_element_id": "el_action",
            "action_predicate": "擊", "season": "春",
        }
        accepted, stats = workflow.validate_relations(context(), [row])
        self.assertEqual(accepted, [])
        self.assertEqual(stats["rejected"], 1)

    def test_hard_validator_rejects_modal_or_negated_predicate(self):
        payload = context()
        payload["text"] = "項羽欲擊劉邦而未行"
        row = {
            "from_entity_id": "ent_a", "to_entity_id": "ent_b",
            "relation_type": "antagonism", "source_element_id": "el_action",
            "action_predicate": "擊",
        }
        accepted, stats = workflow.validate_relations(payload, [row])
        self.assertEqual(accepted, [])
        self.assertEqual(stats["rejected"], 1)

    def test_hard_validator_rejects_wrong_endpoint_types(self):
        payload = context()
        payload["approved_entities"][1]["entity_type"] = "location"
        row = {
            "from_entity_id": "ent_a", "to_entity_id": "ent_b",
            "relation_type": "family", "source_element_id": "el_action",
            "action_predicate": "擊",
        }
        accepted, _stats = workflow.validate_relations(payload, [row])
        self.assertEqual(accepted, [])

    def test_hard_validator_anchors_each_time_field(self):
        payload = context()
        payload["text"] = "冬十月項羽擊劉邦"
        payload["approved_elements"].append({
            "element_id": "el_time", "element_type": "time",
            "text": "冬十月", "entity_ref": "",
        })
        row = {
            "from_entity_id": "ent_a", "to_entity_id": "ent_b",
            "relation_type": "antagonism", "source_element_id": "el_action",
            "action_predicate": "擊", "lunar_year": "冬", "season": "十月",
        }
        accepted, _stats = workflow.validate_relations(payload, [row])
        self.assertEqual(accepted, [])

    def test_hard_validator_deduplicates_symmetric_reverse(self):
        forward = {
            "from_entity_id": "ent_a", "to_entity_id": "ent_b",
            "relation_type": "antagonism", "source_element_id": "el_action",
            "action_predicate": "擊",
        }
        reverse = {**forward, "from_entity_id": "ent_b", "to_entity_id": "ent_a"}
        accepted, stats = workflow.validate_relations(context(), [forward, reverse])
        self.assertEqual(len(accepted), 1)
        self.assertEqual(stats["duplicates"], 1)

    def test_dual_model_run_writes_only_validated_relation(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source_dir = root / "01_source"
            chapter_dir = root / "03_chapter"
            segment_dir = root / "04_segment"
            corpus_dir = root / "05_corpus_segment"
            element_dir = root / "06_element"
            entity_dir = root / "07_entity"
            relation_dir = root / "10_relation"
            control_root = root / ".gigahistoria"
            write_note(source_dir / "src.md", {"type": "source", "title": "史记"}, "")
            write_note(chapter_dir / "ch.md", {"type": "chapter", "chapter_title": "项羽本纪"}, "")
            write_note(segment_dir / "src" / "ch" / "seg.md", {
                "type": "segment", "segment_id": "seg", "review_status": "approved",
            }, "")
            write_note(corpus_dir / "src_han_001" / "ch" / "part_0001" / "cseg.md", {
                "type": "corpus_segment", "corpus_segment_id": "cseg",
                "segment_id": "[[seg]]", "source_id": "[[src]]", "chapter_id": "[[ch]]",
                "original_text": "項羽擊劉邦", "review_status": "approved", "text_hash": "hash",
            }, "")
            stage_status = json.dumps({"B5_element_bind": "approved"})
            for element_id, kind, value, entity in (
                ("el_action", "action", "擊", ""),
                ("el_a", "person", "項羽", "[[ent_a]]"),
                ("el_b", "person", "劉邦", "[[ent_b]]"),
            ):
                write_note(element_dir / "src" / "ch" / f"{element_id}.md", {
                    "type": "element", "element_id": element_id,
                    "corpus_segment_id": "[[cseg]]", "entity_id": entity,
                    "element_type": kind, "element_value": value,
                    "review_status": "approved", "stage_review_statuses": stage_status,
                }, "")
            for stem, entity_id, name in (("ent_a", "PER_A", "項羽"), ("ent_b", "PER_B", "劉邦")):
                write_note(entity_dir / "person" / f"{stem}.md", {
                    "type": "entity", "entity_id": entity_id, "canonical_name": name,
                    "entity_type": "person", "review_status": "approved",
                }, "")
            model_result = {
                "final_relations": [{
                    "from_entity_id": "ent_a", "to_entity_id": "ent_b",
                    "relation_type": "antagonism", "source_element_id": "el_action",
                    "action_predicate": "擊",
                }]
            }
            responses = [
                ModelResponse({"relations": model_result["final_relations"]}, 3, 2),
                ModelResponse(model_result, 4, 3),
            ]
            ready = {"models": [
                {"slot": "model1", "provider": "openai", "model": "m1", "key_configured": True},
                {"slot": "model2", "provider": "openai", "model": "m2", "key_configured": True},
            ]}
            with (
                patch.multiple(
                    generate_semantic_assets,
                    SOURCE_DIR=source_dir, CHAPTER_DIR=chapter_dir,
                    SEGMENT_DIR=segment_dir, CORPUS_DIR=corpus_dir,
                ),
                patch.multiple(
                    workflow,
                    CORPUS_DIR=corpus_dir, OUT_ELEMENT=element_dir,
                    OUT_ENTITY=entity_dir, OUT_RELATION=relation_dir,
                    CONTROL_ROOT=control_root, RUN_ROOT=control_root / "relation_runs",
                    model_run_path=lambda task, run, created: root / "15_model_run" / f"{run}.md",
                ),
                patch.object(workflow, "model_configuration", return_value=ready),
                patch.object(workflow, "cached_model_call", side_effect=responses),
                patch.object(workflow, "_require_b6_gate"),
            ):
                result = workflow.run_ai_relations("史记", "项羽本纪")
            self.assertEqual(result["relation"], 1)
            relation_path = next(relation_dir.rglob("*.md"))
            fields, _body = read_note(relation_path)
            self.assertEqual(fields["source_element_id"], "[[el_action]]")
            self.assertEqual(fields["confidence"], "B")


if __name__ == "__main__":
    unittest.main()
