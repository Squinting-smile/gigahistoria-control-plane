import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import model_library
import credential_store


class ModelLibraryTests(unittest.TestCase):
    def setUp(self):
        model_library._SESSION_KEYS.clear()
        self.temp_dir = tempfile.TemporaryDirectory()
        root = Path(self.temp_dir.name)
        self.patches = [
            patch.object(model_library, "LIBRARY_PATH", root / "model_library.json"),
            patch.object(model_library, "LEGACY_PATH", root / "element_models.json"),
            patch.object(credential_store, "credential_path", return_value=root / "credentials.json"),
        ]
        for item in self.patches:
            item.start()

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.temp_dir.cleanup()

    def profile(self, name: str, key: str = "secret") -> dict:
        return model_library.create_profile(
            {
                "name": name,
                "provider": "openai",
                "base_url": "https://api.example.com/v1",
                "model": f"model-{name}",
                "api_key_env": "",
                "api_key": key,
                "timeout_seconds": 90,
            }
        )

    def test_secret_is_windows_user_encrypted_and_survives_process_memory_reset(self):
        public = self.profile("extractor")
        stored = model_library.LIBRARY_PATH.read_text(encoding="utf-8")
        self.assertNotIn("secret", stored)
        credential_data = (Path(self.temp_dir.name) / "credentials.json").read_text(encoding="utf-8")
        self.assertNotIn("secret", credential_data)
        self.assertTrue(public["key_configured"])
        self.assertEqual(public["key_source"], "windows_user")
        self.assertNotIn("api_key", public)
        model_library._SESSION_KEYS.clear()
        profile = model_library.profile_configuration(public["profile_id"])
        self.assertEqual(model_library.api_key(public["profile_id"], profile), "secret")

    def test_deleting_profile_deletes_encrypted_secret(self):
        public = self.profile("temporary")
        model_library.delete_profile(public["profile_id"])
        self.assertEqual(
            credential_store.get_secret(credential_store.model_secret_key(public["profile_id"])),
            "",
        )

    def test_workflow_bindings_are_independent(self):
        first = self.profile("first")
        second = self.profile("second")
        model_library.save_binding(
            "element", {"model1": first["profile_id"], "model2": second["profile_id"]}
        )
        model_library.save_binding(
            "relation", {"model1": second["profile_id"], "model2": first["profile_id"]}
        )
        element = model_library.workflow_configuration("element")
        relation = model_library.workflow_configuration("relation")
        self.assertEqual(element["binding"]["model1"], first["profile_id"])
        self.assertEqual(relation["binding"]["model1"], second["profile_id"])

    def test_bound_profile_cannot_be_deleted(self):
        first = self.profile("first")
        second = self.profile("second")
        model_library.save_binding(
            "corpus", {"model1": first["profile_id"], "model2": second["profile_id"]}
        )
        with self.assertRaisesRegex(model_library.ModelLibraryError, "仍被工作流使用"):
            model_library.delete_profile(first["profile_id"])

    def test_known_provider_and_official_endpoint_cannot_conflict(self):
        with self.assertRaisesRegex(model_library.ModelLibraryError, "不匹配"):
            model_library.create_profile(
                {
                    "name": "wrong endpoint",
                    "provider": "deepseek",
                    "base_url": "https://api.openai.com/v1",
                    "model": "deepseek-chat",
                    "api_key_env": "DEEPSEEK_API_KEY",
                    "timeout_seconds": 90,
                }
            )

    def test_unambiguous_legacy_slot_secret_migrates_to_bound_profile(self):
        profile = self.profile("extractor", key="")
        verifier = self.profile("verifier", key="")
        for workflow in model_library.WORKFLOWS:
            model_library.save_binding(
                workflow,
                {"model1": profile["profile_id"], "model2": verifier["profile_id"]},
            )
        credential_store.set_secret(
            credential_store.model_secret_key("legacy_model1"), "legacy-secret"
        )

        state = model_library.library_state()

        migrated = next(row for row in state["profiles"] if row["profile_id"] == profile["profile_id"])
        self.assertTrue(migrated["key_configured"])
        self.assertEqual(migrated["key_source"], "windows_user")
        self.assertEqual(
            credential_store.get_secret(
                credential_store.model_secret_key(profile["profile_id"])
            ),
            "legacy-secret",
        )

    def test_ambiguous_legacy_slot_secret_is_not_migrated(self):
        first = self.profile("first", key="")
        second = self.profile("second", key="")
        model_library.save_binding(
            "element", {"model1": first["profile_id"], "model2": second["profile_id"]}
        )
        model_library.save_binding(
            "relation", {"model1": second["profile_id"], "model2": first["profile_id"]}
        )
        credential_store.set_secret(
            credential_store.model_secret_key("legacy_model1"), "legacy-secret"
        )

        state = model_library.library_state()

        self.assertFalse(next(row for row in state["profiles"] if row["profile_id"] == first["profile_id"])["key_configured"])
        self.assertFalse(next(row for row in state["profiles"] if row["profile_id"] == second["profile_id"])["key_configured"])


if __name__ == "__main__":
    unittest.main()
