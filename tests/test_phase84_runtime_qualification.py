"""Qualified downloader pins and non-destructive runtime diagnostics."""
from pathlib import Path
from importlib.metadata import PackageNotFoundError
from unittest import TestCase
from unittest.mock import patch

from runtime_diagnostics import (
    DOWNLOADER_PINS, downloader_qualification, render_downloader_qualification,
)


class RuntimeQualificationTests(TestCase):
    def test_qualified_pins_match_requirements(self):
        root = Path(__file__).resolve().parents[1]
        requirements = (root / "requirements.txt").read_text(encoding="utf-8")
        self.assertIn('yt-dlp[default]==' + DOWNLOADER_PINS[(3, 10)]
                      + '; python_version < "3.11"', requirements)
        self.assertIn('yt-dlp[default]==' + DOWNLOADER_PINS[(3, 11)]
                      + '; python_version >= "3.11"', requirements)

    @patch("runtime_diagnostics.importlib.metadata.version")
    def test_actual_package_metadata_for_both_qualified_runtimes(self, version):
        for minor, pin in DOWNLOADER_PINS.items():
            version.return_value = pin
            self.assertEqual(downloader_qualification((*minor, 13)), ("match", pin))
            version.return_value = "unexpected"
            self.assertEqual(downloader_qualification((*minor, 13)), ("mismatch", pin))
        version.assert_called_with("yt-dlp")

    @patch("runtime_diagnostics.importlib.metadata.version")
    def test_missing_metadata_and_unqualified_runtime(self, version):
        self.assertEqual(downloader_qualification((3, 12, 0)),
                         ("unsupported_runtime", None))
        version.assert_not_called()
        pin = DOWNLOADER_PINS[(3, 10)]
        version.side_effect = PackageNotFoundError("yt-dlp")
        self.assertEqual(downloader_qualification((3, 10)), ("missing", pin))
        version.side_effect = OSError("private path")
        self.assertEqual(downloader_qualification((3, 10)), ("metadata_unavailable", pin))

    @patch("runtime_diagnostics.importlib.metadata.version")
    @patch("runtime_diagnostics.sys.version_info", (3, 11, 0))
    def test_render_does_not_expose_unexpected_package_metadata(self, version):
        version.return_value = "private-build"
        line = render_downloader_qualification()
        self.assertIn("لا يطابق الإصدار المؤهل", line)
        self.assertIn("2026.11.23", line)
        self.assertNotIn("private-build", line)
        version.side_effect = OSError("private path")
        self.assertNotIn("private path", render_downloader_qualification())
