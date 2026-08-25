import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import support_bundle
from app.main import _rotate_audit_log


class SupportBundleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.vault = self.root / "Vault"
        self.control = self.vault / ".gigahistoria"
        (self.vault / "raw").mkdir(parents=True)
        self.control.mkdir(parents=True)
        (self.vault / "raw" / "secret-source.txt").write_text(
            "RAW_SECRET_MARKER", encoding="utf-8"
        )
        (self.control / "remote_access_audit.jsonl").write_text(
            json.dumps({
                "client_ip": "PRIVATE_IP_MARKER", "actor_id": "PRIVATE_ACTOR_MARKER",
                "method": "GET", "path": "/api/health", "status_code": 200,
            }) + "\n",
            encoding="utf-8",
        )

    def tearDown(self):
        self.temp.cleanup()

    def test_bundle_contains_only_redacted_diagnostics(self):
        output_root = self.root / "Support"
        with (
            patch.object(support_bundle, "VAULT_ROOT", self.vault),
            patch.object(support_bundle, "CONTROL_ROOT", self.control),
            patch.object(support_bundle, "inspect_database", return_value={"status": "compatible", "errors": []}),
            patch.object(support_bundle, "library_state", return_value={"profiles": [{}], "bindings": {"element": {"model1": "x", "model2": ""}}}),
        ):
            result = support_bundle.create_support_bundle(str(output_root))
        with zipfile.ZipFile(result["support_bundle"]) as archive:
            combined = "\n".join(archive.read(name).decode("utf-8") for name in archive.namelist())
        self.assertNotIn("RAW_SECRET_MARKER", combined)
        self.assertNotIn("PRIVATE_IP_MARKER", combined)
        self.assertNotIn("PRIVATE_ACTOR_MARKER", combined)
        self.assertIn("/api/health", combined)

    def test_preview_is_read_only(self):
        output_root = self.root / "NotCreatedByPreview"
        with patch.object(support_bundle, "VAULT_ROOT", self.vault):
            preview = support_bundle.preview_support_bundle(str(output_root))
        self.assertTrue(preview["can_execute"])
        self.assertFalse(output_root.exists())

    def test_access_log_rotation_keeps_bounded_history(self):
        path = self.control / "remote_access_audit.jsonl"
        path.write_text("1234567890", encoding="utf-8")
        for generation in range(1, 8):
            _rotate_audit_log(path, max_bytes=5, keep=3)
            path.write_text(f"generation-{generation}", encoding="utf-8")
        self.assertTrue(path.with_name(path.name + ".1").is_file())
        self.assertTrue(path.with_name(path.name + ".3").is_file())
        self.assertFalse(path.with_name(path.name + ".4").exists())


if __name__ == "__main__":
    unittest.main()
