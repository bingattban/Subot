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
from runtime_safety import SecretFormatter, owner_id, owner_only, public_url_syntax, read_env_int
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

    def test_whisper_env_defaults(self):
        names = ("WHISPER_CPU_THREADS", "WHISPER_BEAM_SIZE", "WHISPER_BATCH_SIZE")
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(tuple(read_env_int(n, d) for n, d in zip(names, (2, 5, 0))), (2, 5, 0))

    def test_whisper_env_valid_integers(self):
        for raw, expected in (("8", 8), ("  5  ", 5), ("0", 0), ("-1", -1), ("11", 11)):
            with self.subTest(raw=raw), patch.dict(os.environ, {"WHISPER_BEAM_SIZE": raw}):
                self.assertEqual(read_env_int("WHISPER_BEAM_SIZE", 5), expected)

    def test_whisper_env_invalid_value_redacted(self):
        for raw in ("", "abc", "2.5", "synthetic-private-value", "9" * 5000):
            with self.subTest(length=len(raw)), patch.dict(os.environ, {"WHISPER_BEAM_SIZE": raw}):
                with self.assertLogs("runtime_safety", level="WARNING") as logs:
                    self.assertEqual(read_env_int("WHISPER_BEAM_SIZE", 5), 5)
                self.assertIn("WHISPER_BEAM_SIZE", logs.output[0])
                if raw:
                    self.assertNotIn(raw, logs.output[0])

    def test_whisper_configuration_assignments(self):
        tree = ast.parse((ROOT / "subtitle_service.py").read_text(encoding="utf-8"))
        service = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "SubtitleService")
        init = next(node for node in service.body if isinstance(node, ast.FunctionDef) and node.name == "__init__")
        start = next(i for i, node in enumerate(init.body) if isinstance(node, ast.Assign)
                     and isinstance(node.targets[0], ast.Attribute) and node.targets[0].attr == "whisper_threads")
        end = next(i for i, node in enumerate(init.body) if isinstance(node, ast.Assign)
                   and isinstance(node.targets[0], ast.Attribute) and node.targets[0].attr == "context_translation")
        settings = compile(ast.Module(body=init.body[start:end], type_ignores=[]), "<settings>", "exec")
        for values, expected in (
            ({"WHISPER_CPU_THREADS": "invalid", "WHISPER_BEAM_SIZE": "", "WHISPER_BATCH_SIZE": "bad"}, (2, 5, 0)),
            ({"WHISPER_CPU_THREADS": "4", "WHISPER_BEAM_SIZE": "12", "WHISPER_BATCH_SIZE": "8"}, (4, 12, 8)),
            ({"WHISPER_CPU_THREADS": "-2", "WHISPER_BEAM_SIZE": "0", "WHISPER_BATCH_SIZE": "9"}, (1, 1, 0)),
        ):
            with self.subTest(expected=expected), patch.dict(os.environ, values, clear=True):
                obj = SimpleNamespace()
                exec(settings, {"self": obj, "read_env_int": read_env_int})
                self.assertEqual((obj.whisper_threads, obj.whisper_beam, obj.whisper_batch_size), expected)

if __name__ == "__main__":
    unittest.main()
