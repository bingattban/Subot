"""Offline tests for the public development snapshot; no real media or secrets."""
import ast
import asyncio
import logging
import math
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from personal_glossary import PersonalGlossary
from runtime_safety import SecretFormatter, owner_id, owner_only, public_url_syntax
from subtitle_quality import timing_parts, context_groups
from video_duration import require_duration, require_video_info, VideoDurationError

ROOT = Path(__file__).resolve().parents[1]

class BaselineTests(unittest.TestCase):
    def test_python_syntax(self):
        for p in ROOT.rglob("*.py"):
            if any(part in {".git", ".venv"} for part in p.parts):
                continue
            with self.subTest(path=p.name):
                ast.parse(p.read_text(encoding="utf-8"), filename=str(p))

    def test_public_tree_excludes_private_data(self):
        tracked = subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT).decode().split("\0")
        forbidden = {"personal_glossary.json", "translation_glossary.json", ".env"}
        for name in filter(None, tracked):
            p = Path(name)
            self.assertNotIn(p.name, forbidden)
            self.assertFalse(p.name.startswith(".env.") and p.name != ".env.example")
            self.assertNotIn(p.suffix.lower(), {".log", ".sqlite3", ".db", ".pem", ".key", ".pfx", ".srt", ".vtt", ".wav", ".mp4", ".mp3"})
            self.assertFalse(set(p.parts) & {"temp", "asr_checkpoints", "models"})

    def test_duration_boundary(self):
        self.assertEqual(require_duration(18000), 18000)
        for value in (18000.001, 0, -1, None, True, math.nan, math.inf):
            with self.subTest(value=value), self.assertRaises(VideoDurationError):
                require_duration(value)

    def test_live_video_rejected(self):
        with self.assertRaises(VideoDurationError):
            require_video_info({"is_live": True, "duration": 120})

    def test_subtitle_timing(self):
        self.assertEqual(timing_parts("00:00:01,000 --> 00:00:02,500"), (1000, 2500))
        with self.assertRaises(ValueError):
            timing_parts("00:00:02,000 --> 00:00:01,000")

    def test_context_off_keeps_cues(self):
        cues = [("00:00:01,000 --> 00:00:02,000", ["first"]),
                ("00:00:02,100 --> 00:00:03,000", ["second"])]
        self.assertEqual(len(list(context_groups(cues, enabled=False))), 2)

    def test_missing_private_glossary(self):
        with tempfile.TemporaryDirectory() as root:
            glossary = PersonalGlossary(Path(root) / "missing.json")
            self.assertIsNone(glossary.lookup("example", "en"))

    def test_url_syntax(self):
        self.assertTrue(public_url_syntax("https://example.com/video"))
        for url in ("http://127.0.0.1", "http://169.254.169.254", "http://localhost", "file:///tmp/test", "https://user:pass@example.com"):
            with self.subTest(url=url):
                self.assertFalse(public_url_syntax(url))

    def test_owner_guard(self):
        async def handler(update, context):
            return "ok"
        guarded = owner_only(handler, owner_id("123"))
        def run(uid, kind):
            update = SimpleNamespace(effective_user=SimpleNamespace(id=uid), effective_chat=SimpleNamespace(type=kind))
            return asyncio.run(guarded(update, None))
        self.assertEqual(run(123, "private"), "ok")
        self.assertIsNone(run(124, "private"))
        self.assertIsNone(run(123, "group"))

    def test_logging_redacts_configured_value(self):
        sample = "synthetic-test-value"
        record = logging.LogRecord("test", logging.ERROR, "", 1, "failure %s", (sample,), None)
        with patch.dict(os.environ, {"BOT_TOKEN": sample}):
            result = SecretFormatter("%(message)s").format(record)
        self.assertNotIn(sample, result)
        self.assertIn("[REDACTED]", result)

if __name__ == "__main__":
    unittest.main()
