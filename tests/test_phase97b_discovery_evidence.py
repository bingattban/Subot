"""Offline evidence of observed caption discovery and unsupported extraction."""
import ast
import logging
import sys
from pathlib import Path
from types import ModuleType
from unittest import TestCase
from unittest.mock import Mock, patch

from runtime_safety import RuntimeEvents, metadata_failure_detail
from urllib.error import HTTPError
import test_phase89b_metadata_evidence as metadata


class UnsupportedExtractionTests(TestCase):
    def setUp(self):
        class UnsupportedError(metadata.ExtractorError):
            pass
        self.UnsupportedError = UnsupportedError
        utils = ModuleType("yt_dlp.utils")
        utils.ExtractorError = metadata.ExtractorError
        utils.DownloadError = metadata.DownloadError
        utils.UnsupportedError = UnsupportedError
        net = ModuleType("yt_dlp.networking.exceptions")
        net.HTTPError = metadata.NetworkHTTPError
        p = patch.dict(sys.modules, {utils.__name__: utils, net.__name__: net})
        p.start()
        self.addCleanup(p.stop)

    def test_typed_unsupported_wrapped_not_generic_message(self):
        error = metadata.DownloadError("private", self.UnsupportedError("private URL"))
        self.assertEqual(metadata_failure_detail(error), "metadata_unsupported_extractor")
        self.assertEqual(metadata_failure_detail(RuntimeError("Unsupported URL")),
                         "metadata_unavailable")
        events = RuntimeEvents()
        events.record("video", "metadata", "failed", detail=metadata_failure_detail(error))
        self.assertIn("metadata_unsupported_extractor", events.report())
        self.assertNotIn("private", events.report())

    def test_access_denial_takes_precedence(self):
        error = self.UnsupportedError("private", HTTPError("https://private.invalid", 403, "secret", {}, None))
        self.assertEqual(metadata_failure_detail(error), "metadata_access_denied HTTP 403")


class CaptionInventoryTests(TestCase):
    def setUp(self):
        tree = ast.parse((Path(__file__).resolve().parents[1] / "subtitle_service.py").read_text(encoding="utf-8"))
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "SubtitleService")
        names = {"check_and_download_arabic_subtitles", "check_and_download_other_subtitles",
                 "_find_lang_key", "_rank_foreign_subtitles"}
        nodes = [n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name in names]
        harness = ast.ClassDef(name="Harness", bases=[], keywords=[], body=nodes, decorator_list=[])
        from typing import Optional, Tuple, Dict, List
        env = dict(Optional=Optional, Tuple=Tuple, Dict=Dict, List=List, Path=Path,
                   require_video_info=lambda info: None, logger=logging.getLogger(__name__))
        exec(compile(ast.fix_missing_locations(ast.Module(body=[harness], type_ignores=[])),
                     "<caption discovery>", "exec"), env)
        self.s = env["Harness"]()
        self.s._normalize_url = lambda url: url
        self.s._normalize_lang = lambda lang: lang
        self.info = {"duration": 60, "subtitles": {}, "automatic_captions": {}}
        self.s._get_full_video_info = Mock(return_value=self.info)
        self.s._cache_key = Mock(return_value="fixture")
        self.s._get_cached_file = Mock(return_value=None)
        self.s._snapshot_cache = Mock(return_value=None)
        self.s._download_subtitles = Mock(return_value=None)
        self.s._store_cached_file = Mock(side_effect=lambda key, path: path)
        self.s._can_prepare_translation_route = Mock(return_value=False)
        self.events = RuntimeEvents()
        p = patch("runtime_safety.runtime_events", self.events)
        p.start()
        self.addCleanup(p.stop)

    def test_empty_inventory_not_failed_download(self):
        for method in (self.s.check_and_download_arabic_subtitles,
                       self.s.check_and_download_other_subtitles):
            self.assertIsNone(method("fixture"))
        self.s._download_subtitles.assert_not_called()
        report = self.events.report()
        self.assertEqual(report.count("| search | no_valid_results | caption_inventory_empty | count=0"), 2)
        self.assertNotIn("caption_candidates_exhausted", report)

    def test_arabic_manual_to_auto_fallback_preserved(self):
        self.info["subtitles"] = {"ar": [{}]}
        self.info["automatic_captions"] = {"ar": [{}]}
        self.s._download_subtitles.side_effect = [None, "fixture.srt"]
        self.assertEqual(self.s.check_and_download_arabic_subtitles("fixture"), "fixture.srt")
        self.assertEqual([c.args for c in self.s._download_subtitles.call_args_list],
                         [("fixture", ["ar"], True, False), ("fixture", ["ar"], False, True)])
        report = self.events.report()
        self.assertIn("candidate_available | count=2", report)
        self.assertNotIn("caption_candidates_exhausted", report)

    def test_arabic_download_failure_not_empty(self):
        self.info["subtitles"] = {"ar": [{}]}
        self.assertIsNone(self.s.check_and_download_arabic_subtitles("fixture"))
        self.assertIn("caption_candidates_exhausted | count=1", self.events.report())
        self.assertNotIn("caption_inventory_empty", self.events.report())

    def test_foreign_unavailable_routes_not_empty_and_order_preserved(self):
        self.info["subtitles"] = {"fr": [{}], "en": [{}]}
        self.info["automatic_captions"] = {"en": [{}]}
        self.assertIsNone(self.s.check_and_download_other_subtitles("fixture"))
        self.assertEqual([c.args[0] for c in self.s._can_prepare_translation_route.call_args_list],
                         ["en", "fr", "en"])
        self.s._download_subtitles.assert_not_called()
        self.assertIn("caption_candidates_exhausted | count=3", self.events.report())
        self.assertNotIn("caption_inventory_empty", self.events.report())

    def test_exception_fixed_and_no_extra_attempt(self):
        self.info["subtitles"] = {"ar": [{}]}
        self.s._download_subtitles.side_effect = RuntimeError("private-fixture")
        with self.assertLogs(level="ERROR") as logs:
            self.assertIsNone(self.s.check_and_download_arabic_subtitles("fixture"))
        self.s._download_subtitles.assert_called_once()
        report = self.events.report()
        self.assertIn("caption_search_failed", report)
        self.assertNotIn("caption_inventory_empty", report)
        self.assertNotIn("private-fixture", report + " ".join(logs.output))

    def test_cache_hit_does_not_invent_discovery(self):
        self.s._get_cached_file.return_value = "fixture.srt"
        self.assertEqual(self.s.check_and_download_arabic_subtitles("fixture"), "fixture.srt")
        self.assertEqual(sum(self.events.outcome_counts().values()), 0)
