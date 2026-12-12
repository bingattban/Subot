"""Offline diagnostic coverage; all metadata and payloads are synthetic."""
import ast
import hashlib
import logging
import os
from itertools import islice
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Dict
from unittest import TestCase
from unittest.mock import Mock, patch

from providers import MovieIdentity, ProviderRegistry, ProviderBatch, SubtitleCandidate, ProviderError
from runtime_safety import RuntimeEvents
from subtitle_quality import usable_translation


class RejectionTests(TestCase):
    def setUp(self):
        self.events = RuntimeEvents()
        p = patch("providers.runtime_events", self.events)
        p.start()
        self.addCleanup(p.stop)
        self.movie = MovieIdentity("fixture", 2010, 42)
        self.provider = Mock(key="subdl")
        self.provider.configured.return_value = True

    def test_fixed_rejection_counts_preserve_selection(self):
        good = SubtitleCandidate(self.movie, "en", "fixture-id")
        self.provider.search.return_value = ProviderBatch((
            object(), SubtitleCandidate(MovieIdentity("private-title", 2011, 42), "ar", "wrong"),
            SubtitleCandidate(self.movie, "und", "unknown"), SubtitleCandidate(self.movie, "ar", ""),
            good, good))
        result = ProviderRegistry([self.provider]).search(self.movie)
        self.assertEqual(tuple(x.candidate for x in result.candidates), (good,))
        self.assertFalse(result.incomplete)
        report = self.events.report()
        for code in ("candidate_shape_invalid", "wrong_movie", "language",
                     "candidate_id_missing", "candidate_duplicate"):
            self.assertIn(f"| subdl | search | blocked | {code} | count=1", report)
        self.assertNotIn("private-title", report)
        self.assertNotIn("fixture-id", report)

    def test_partial_and_rejected_not_claimed_complete(self):
        self.provider.search.return_value = ProviderBatch((
            SubtitleCandidate(self.movie, "und", "unknown"),), True)
        result = ProviderRegistry([self.provider]).search(self.movie)
        self.assertTrue(result.incomplete)
        self.assertEqual(result.candidates, ())
        self.assertIn("| subdl | search | partial", self.events.report())
        self.assertIn("| subdl | search | blocked | language", self.events.report())

    def test_provider_failure_is_not_rejected_inventory(self):
        self.provider.search.side_effect = ProviderError("private-fixture")
        result = ProviderRegistry([self.provider]).search(self.movie)
        self.assertTrue(result.incomplete)
        self.assertIn("| subdl | search | provider_error", self.events.report())
        self.assertNotIn("| subdl | search | no_valid_results", self.events.report())
        self.assertNotIn("private-fixture", self.events.report())


class OutputEvidenceTests(TestCase):
    def setUp(self):
        tree = ast.parse((Path(__file__).resolve().parents[1] / "subtitle_service.py").read_text(encoding="utf-8"))
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "SubtitleService")
        names = {"translate_subtitle_to_arabic", "_generate_output_formats", "_translate_subtitle_content_impl"}
        nodes = [n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name in names]
        env = dict(Dict=Dict, ProgressCallback=object, Path=Path, os=os, hashlib=hashlib,
                   logger=logging.getLogger(__name__), detect=Mock(return_value="en"),
                   context_groups=lambda blocks, *a, **kw: iter((timing, " ".join(lines), 1) for timing, lines in blocks),
                   islice=islice, digest=lambda value: "fixture-batch",
                   usable_translation=usable_translation, _used_source=Mock())
        exec(compile(ast.Module(body=nodes, type_ignores=[]), "<output evidence>", "exec"), env)
        self.env = env
        self.s = Mock()
        self.s._normalize_lang.side_effect = lambda x: x
        self.s._get_cached_outputs.return_value = None
        self.s._normalize_srt.side_effect = lambda x: x
        self.s._translate_subtitle_content.return_value = "fixture"
        self.s._store_cached_outputs.side_effect = lambda key, outputs: outputs
        self.s._generate_output_formats.return_value = {"srt": "fixture"}
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "fixture.srt"
        self.path.write_text("fixture", encoding="utf-8")
        self.events = RuntimeEvents()
        p = patch("runtime_safety.runtime_events", self.events)
        p.start()
        self.addCleanup(p.stop)

    def translate(self, source="en"):
        return self.env["translate_subtitle_to_arabic"](self.s, str(self.path), source)

    def test_input_read_failure_does_not_echo_path(self):
        self.path.unlink()
        with self.assertRaises(FileNotFoundError), self.assertLogs(level="ERROR") as logs:
            self.translate()
        self.assertIn("translation_input_failed", self.events.report())
        self.assertNotIn(str(self.path), " ".join(logs.output))
        self.s._translate_subtitle_content.assert_not_called()

    def test_unknown_language_detection_failure(self):
        self.s._extract_text_only.return_value = "fixture"
        self.env["detect"].side_effect = ValueError("private-fixture")
        with self.assertRaises(ValueError):
            self.translate(None)
        self.assertIn("translation_unknown_language", self.events.report())
        self.assertNotIn("private-fixture", self.events.report())

    def test_output_failure_distinct_from_cache_write(self):
        self.s._generate_output_formats.side_effect = OSError("private-fixture")
        with self.assertRaises(OSError):
            self.translate()
        self.s._store_cached_outputs.assert_not_called()
        self.assertIn("translation_output_failed", self.events.report())
        self.s._generate_output_formats.side_effect = None
        self.s._store_cached_outputs.side_effect = OSError("private-fixture")
        with self.assertRaises(OSError):
            self.translate()
        self.assertIn("translation_cache_write_failed", self.events.report())

    def test_cached_and_arabic_paths_do_not_invoke_translation(self):
        self.s._get_cached_outputs.return_value = {"srt": "cached"}
        self.assertEqual(self.translate(), {"srt": "cached"})
        self.s._generate_output_formats.assert_not_called()
        self.s._get_cached_outputs.return_value = None
        self.assertEqual(self.translate("ar"), {"srt": "fixture"})
        self.s._translate_subtitle_content.assert_not_called()
        self.assertEqual(sum(self.events.outcome_counts().values()), 0)

    def test_output_writer_records_only_existing_validation(self):
        self.s._new_temp_dir.return_value = self.root
        self.s._parse_srt_blocks.return_value = []
        generate = self.env["_generate_output_formats"]
        with self.assertRaises(ValueError):
            generate(self.s, "")
        self.assertIn("| output_validation | failed | translation_output_empty", self.events.report())
        self.s._parse_srt_blocks.return_value = [("00:00:01,000 --> 00:00:02,000", ["fixture"])]
        self.s._convert_srt_to_vtt.return_value = "WEBVTT"
        self.s._extract_text_only.return_value = "fixture"
        output = generate(self.s, "fixture")
        self.assertEqual(set(output), {"srt", "vtt", "txt"})
        self.assertTrue(all(Path(path).is_file() for path in output.values()))
        self.assertIn("| output_validation | ok | translation_output_ready | count=3", self.events.report())

    def test_invalid_batch_not_persisted(self):
        self.s._parse_srt_blocks.return_value = [("00:00:01,000 --> 00:00:02,000", ["We should leave this place immediately."])]
        self.s.personal_glossary.lookup.return_value = None
        self.s.use_glossary = False
        self.s.context_translation = False
        self.s.opus_batch_size = 2
        self.s.resume_store.read_batch.return_value = None
        self.s._translate_batch_fast.return_value = []
        with self.assertRaisesRegex(RuntimeError, "Incomplete or invalid translation batch"):
            self.env["_translate_subtitle_content_impl"](self.s, "fixture", "en")
        self.s.resume_store.save_batch.assert_not_called()
        self.assertIn("translation_batch_invalid", self.events.report())
