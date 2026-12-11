"""Offline regression for index stage reporting; no external requests."""
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from corpus_setup import CorpusSetup
from tools.build_opensubtitles import build
from runtime_diagnostics import render_corpus_counts


class IndexStageTests(TestCase):
    def test_builder_reports_stages_in_order(self):
        rows = [("one two three", "واحد اثنان ثلاثة",
                 f"en/2000/{i}/1.xml.gz\tar/2000/{i}/2.xml.gz\t1\t1")
                for i in range(1, 4)]
        phases = []
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "index.sqlite3"
            with patch("tools.build_opensubtitles.rows", return_value=iter(rows)):
                stats = build([("en", "unused")], output, phase=phases.append)
            self.assertTrue(output.is_file())
            self.assertEqual(stats["en"]["indexed"], 1)
        self.assertEqual(phases, ["scan", "consensus", "count", "select", "verify", "publish"])

    def test_stage_timing_and_guard_reset(self):
        with tempfile.TemporaryDirectory() as tmp:
            setup = CorpusSetup(Path(tmp) / "index.sqlite3", reserve_bytes=0)
            setup._update(state="indexing")
            with patch("corpus_setup.monotonic", return_value=10):
                setup._stage("scan")
            with patch("corpus_setup.monotonic", return_value=12):
                setup._guard()
            with patch("corpus_setup.monotonic", return_value=15):
                status = setup.status()
                self.assertEqual(status["stage_seconds"], 5)
                self.assertEqual(status["guard_seconds_ago"], 3)
                setup._stage("consensus")
                self.assertNotIn("guard_seconds_ago", setup.status())
                self.assertEqual(setup.status()["stage_seconds"], 0)
                setup._update(state="ready")
                self.assertNotIn("stage_seconds", setup.status())

    def test_failed_guard_does_not_record_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            setup = CorpusSetup(Path(tmp) / "index.sqlite3")
            setup._update(state="indexing")
            setup._stage("consensus")
            setup.stop()
            with self.assertRaises(InterruptedError):
                setup._guard()
            self.assertNotIn("guard_seconds_ago", setup.status())

    def test_render_only_known_active_stage_and_numeric_age(self):
        service = SimpleNamespace(subtitle_corpus=SimpleNamespace(entries=0))
        status = {"state":"indexing", "stage":"consensus", "stage_seconds":30,
                  "guard_seconds_ago":2, "entries":0, "max_entries":500000}
        rendered = "\n".join(render_corpus_counts(service,status))
        self.assertIn("حساب توافق الأصوات", rendered)
        self.assertIn("ثانية): 30", rendered)
        self.assertIn("ثانية): 2", rendered)
        for changed in (dict(status, stage="private"),dict(status,state="ready")):
            text = "\n".join(render_corpus_counts(service,changed))
            self.assertNotIn("مرحلة الفهرسة الحالية", text)
            self.assertNotIn("private", text)
