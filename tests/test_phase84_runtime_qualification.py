"""Qualified downloader pins and non-destructive runtime diagnostics."""
from pathlib import Path
from importlib.metadata import PackageNotFoundError
from unittest import TestCase
from unittest.mock import patch

from runtime_diagnostics import (
    DOWNLOADER_PINS, downloader_qualification, render_downloader_qualification,
    zerogpu_python_documented, render_zerogpu_python,
)


class RuntimeQualificationTests(TestCase):
    def test_qualified_pins_match_requirements(self):
        root = Path(__file__).resolve().parents[1]
        requirements = (root / "requirements.txt").read_text(encoding="utf-8")
        self.assertIn('yt-dlp[default]==' + DOWNLOADER_PINS[(3, 10)]
                      + '; python_version < "3.11"', requirements)
        for minor in ((3, 11), (3, 12)):
            self.assertIn('yt-dlp[default]==' + DOWNLOADER_PINS[minor]
                          + '; python_version >= "3.11"', requirements)

    @patch("runtime_diagnostics.importlib.metadata.version")
    def test_actual_package_metadata_for_ci_runtimes(self, version):
        for minor, pin in DOWNLOADER_PINS.items():
            version.return_value = pin
            self.assertEqual(downloader_qualification((*minor, 13)), ("match", pin))
            version.return_value = "unexpected"
            self.assertEqual(downloader_qualification((*minor, 13)), ("mismatch", pin))
        version.assert_called_with("yt-dlp")

    @patch("runtime_diagnostics.importlib.metadata.version")
    def test_missing_metadata_and_unqualified_runtime(self, version):
        self.assertEqual(downloader_qualification((3, 13, 0)),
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

    def test_zerogpu_documentation_distinct_from_ci_target(self):
        for version in ((3, 10, 13), (3, 12, 12)):
            self.assertTrue(zerogpu_python_documented(version))
        for version in ((3, 10, 22), (3, 11, 18), (3, 12, 1), (3, 13, 0)):
            self.assertFalse(zerogpu_python_documented(version))

    def test_zerogpu_label_is_not_gpu_success(self):
        with patch("runtime_diagnostics.sys.version_info", (3, 10, 13)):
            self.assertIn("ضمن الإصدارات الموثقة", render_zerogpu_python())
            self.assertIn("ليس اختبار GPU", render_zerogpu_python())
        with patch("runtime_diagnostics.sys.version_info", (3, 11, 18)):
            self.assertIn("غير مدرج", render_zerogpu_python())
