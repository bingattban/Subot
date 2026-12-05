"""Compare the reviewed source fingerprint without touching private files."""
import tempfile
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch
from runtime_safety import FINGERPRINT_FILES, compute_source_fingerprint, source_fingerprint, RuntimeEvents

class SourceFingerprintTests(TestCase):
    def fixture(self, root):
        for name in FINGERPRINT_FILES:
            (root/name).write_bytes(name.encode("ascii"))

    def test_deterministic_and_private_data_ignored(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            self.fixture(root)
            first=compute_source_fingerprint(root)
            self.assertRegex(first,r"^[a-f0-9]{64}$")
            (root/"personal_glossary.json").write_text("private")
            (root/".env").write_text("private")
            self.assertEqual(first,compute_source_fingerprint(root))
            (root/"app.py").write_bytes(b"changed")
            self.assertNotEqual(first,compute_source_fingerprint(root))

    def test_missing_and_symlink_fail_closed(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            self.fixture(root)
            (root/"app.py").unlink()
            self.assertIsNone(compute_source_fingerprint(root))
            (root/"app.py").symlink_to(root/"handlers.py")
            self.assertIsNone(compute_source_fingerprint(root))

    def test_report_contains_only_digest_and_cache_is_stable(self):
        source_fingerprint.cache_clear()
        try:
            with patch("runtime_safety.compute_source_fingerprint",return_value="a"*64) as compute:
                self.assertIn("Public source fingerprint v1: "+"a"*64,RuntimeEvents().report())
                self.assertEqual(source_fingerprint(),"a"*64)
                compute.assert_called_once()
        finally:
            source_fingerprint.cache_clear()
