import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import services


class EntityGovernanceTests(unittest.TestCase):
    def test_scoped_view_keeps_global_cross_chapter_merge_candidate(self):
        with tempfile.TemporaryDirectory() as directory:
            vault = Path(directory)
            element_one = vault / "06_element" / "e1.md"
            element_two = vault / "06_element" / "e2.md"
            entity_one = vault / "07_entity" / "person" / "ent_one.md"
            entity_two = vault / "07_entity" / "person" / "ent_two.md"
            notes = {
                element_one: ({"type": "element", "element_id": "ELE_1", "element_value": "项羽", "entity_id": "[[ent_one]]"}, ""),
                element_two: ({"type": "element", "element_id": "ELE_2", "element_value": "项羽", "entity_id": "[[ent_two]]"}, ""),
                entity_one: ({"type": "entity", "entity_id": "ENT_1", "canonical_name": "项羽", "aliases": ["羽"], "entity_type": "person", "review_status": "approved"}, ""),
                entity_two: ({"type": "entity", "entity_id": "ENT_2", "canonical_name": "项羽", "aliases": ["羽"], "entity_type": "person", "review_status": "approved"}, ""),
            }

            def iter_notes(root):
                return {
                    "06_element": [element_one, element_two],
                    "07_entity": [entity_one, entity_two],
                    "08_evidence": [],
                    "10_relation": [],
                }.get(root.name, [])

            def source_context(path, _fields):
                if path == element_one:
                    return "SRC_1", "史记", "CH_1", "项羽本纪", None
                if path == element_two:
                    return "SRC_2", "汉书", "CH_2", "高帝纪", None
                return "", "", "", "", None

            with (
                patch.object(services, "VAULT_ROOT", vault),
                patch.object(services, "iter_notes", side_effect=iter_notes),
                patch.object(services, "read_note", side_effect=lambda path: notes[path]),
                patch.object(services, "source_context", side_effect=source_context),
                patch.object(services, "_scope_matches", side_effect=lambda path, *_: path == element_one),
            ):
                data = services._entity_governance_data("史记", "项羽本纪")

        self.assertEqual([row["entity_id"] for row in data["rows"]], ["ENT_1"])
        self.assertEqual(len(data["merge_candidates"]), 1)
        self.assertEqual(data["merge_candidates"][0]["member_entity_ids"], ["ENT_1", "ENT_2"])
        self.assertEqual(data["alias_conflict_groups"][0]["alias"], "羽")

    def test_merge_preview_requires_every_member_chapter_to_finish_b10(self):
        candidate = {
            "candidate_id": "EGC_1",
            "member_entity_ids": ["ENT_1", "ENT_2"],
            "member_chapter_ids": ["CH_1", "CH_2"],
            "affected_elements": 2,
            "affected_relations": 1,
            "affected_evidence": 1,
        }

        def gate(_stage, chapter_id):
            return [{"state": "completed"}] if chapter_id == "CH_1" else [{"state": "pending_review"}]

        with (
            patch.object(services, "_entity_governance_data", return_value={"merge_candidates": [candidate]}),
            patch.object(services, "list_review_plans", return_value=[]),
            patch.object(services, "show_stage_gate", side_effect=gate),
        ):
            result = services.preview_entity_merge_plan(candidate_ids=["EGC_1"])

        self.assertFalse(result["can_execute"])
        self.assertIn("篇章 CH_2 尚未完成 B10", result["blocking_reasons"])

    def test_merge_preview_blocks_duplicate_active_plan(self):
        candidate = {
            "candidate_id": "EGC_1",
            "member_entity_ids": ["ENT_1", "ENT_2"],
            "member_chapter_ids": ["CH_1", "CH_2"],
            "affected_elements": 2,
            "affected_relations": 0,
            "affected_evidence": 0,
        }
        with (
            patch.object(services, "_entity_governance_data", return_value={"merge_candidates": [candidate]}),
            patch.object(services, "list_review_plans", return_value=[{"plan_id": "RP_B11", "stage": "B11_cross_chapter_merge", "state": "planned"}]),
            patch.object(services, "show_stage_gate", return_value=[{"state": "completed"}]),
        ):
            result = services.preview_entity_merge_plan(candidate_ids=["EGC_1"])

        self.assertFalse(result["can_execute"])
        self.assertIn("已有未归档的 B11 审核计划 RP_B11", result["blocking_reasons"])

    def test_merge_preview_rejects_stale_candidate_selection(self):
        with (
            patch.object(services, "_entity_governance_data", return_value={"merge_candidates": []}),
            patch.object(services, "list_review_plans", return_value=[]),
        ):
            result = services.preview_entity_merge_plan(candidate_ids=["EGC_STALE"])

        self.assertFalse(result["can_execute"])
        self.assertTrue(any("候选已变化" in reason for reason in result["blocking_reasons"]))

    def test_element_guidance_routes_to_embedded_workspace(self):
        result = services._generation_action("B3_element_draft", {})
        self.assertIsNotNone(result)
        action = result[2]
        self.assertEqual(action["page"], "generate")
        self.assertEqual(action["params"]["anchor"], "element-extraction")


if __name__ == "__main__":
    unittest.main()
