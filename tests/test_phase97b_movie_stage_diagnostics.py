"""Phase 97B part 1: offline stage evidence, no live sources or private data."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

from movie_search_service import MovieSearchService
from movie_telegram import MovieTelegram
from providers import (MovieIdentity, ProviderBatch, ProviderConfigError,
                       ProviderError, ProviderRegistry, SubtitleCandidate,
                       SubtitleProvider, normalize_language)
from runtime_safety import RuntimeEvents

MOVIE = MovieIdentity("Fixture", 2010, 42, "tt1234567")
DATA = b"1\n00:00:01,000 --> 00:00:02,000\nHello\n"


class Source(SubtitleProvider):
    key = "subdl"

    def __init__(self, *, partial=False, languages=("en",), configured=True):
        self.partial = partial
        self.languages = languages
        self.enabled = configured
        self.download = Mock(return_value=DATA)

    def configured(self):
        return self.enabled

    def search(self, movie):
        return ProviderBatch(tuple(SubtitleCandidate(movie, lang, str(i))
                                   for i, lang in enumerate(self.languages)), self.partial)

    def download(self, candidate):
        raise AssertionError("Instance mock required")


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.events = RuntimeEvents()
        p = patch("movie_search_service.runtime_events", self.events)
        p.start()
        self.addCleanup(p.stop)

    def service(self, source):
        return MovieSearchService(resolver=Mock(), registry=ProviderRegistry([source]))

    def test_complete_empty_is_distinct_from_partial_empty_and_cached(self):
        s = self.service(Source(languages=()))
        self.assertIsNone(s.find_subtitle(MOVIE))
        self.assertIsNone(s.find_subtitle(MOVIE))
        s = self.service(Source(partial=True, languages=()))
        for _ in range(2):
            with self.assertRaises(ProviderError):
                s.find_subtitle(MOVIE)
        report = self.events.report()
        self.assertEqual(report.count("| movie | search | no_valid_results | candidate_missing"), 1)
        self.assertEqual(report.count("| movie | search | partial | discovery_incomplete"), 2)
        self.assertNotIn("| movie | download |", report)

    def test_unconfigured_is_blocked_not_empty(self):
        with self.assertRaises(ProviderConfigError):
            self.service(Source(configured=False)).find_subtitle(MOVIE)
        report = self.events.report()
        self.assertIn("| movie | search | blocked | no_provider_configured", report)
        self.assertNotIn("candidate_missing", report)

    def test_adapter_failure_is_partial_not_empty(self):
        source = Source()
        source.search = Mock(side_effect=ProviderError("fixture-private-error"))
        with self.assertRaises(ProviderError):
            self.service(source).find_subtitle(MOVIE)
        report = self.events.report()
        self.assertIn("| movie | search | partial | discovery_incomplete", report)
        self.assertNotIn("candidate_missing", report)
        self.assertNotIn("fixture-private-error", report)

    def test_failed_download_distinguished_from_discovery(self):
        source = Source()
        source.download.return_value = b"invalid fixture"
        with self.assertRaises(ProviderError):
            self.service(source).find_subtitle(MOVIE)
        report = self.events.report()
        self.assertIn("| movie | search | ok | candidate_available", report)
        self.assertIn("| movie | download | failed | candidate_download_failed", report)
        self.assertNotIn("invalid fixture", report)

    def test_fallback_retains_partial_evidence_and_legacy_result(self):
        source = Source(languages=("ar", "en"))
        source.download.side_effect = [ProviderError("fixture-private-error"), DATA]
        result = self.service(source).find_subtitle(MOVIE)
        self.assertEqual(result.selected.language.code, "en")
        self.assertEqual(result.data, DATA)
        self.assertTrue(result.incomplete)
        report = self.events.report()
        self.assertIn("| movie | download | partial | candidate_download_partial | count=1", report)
        self.assertNotIn("fixture-private-error", report)

    def test_concurrent_discovery_outcomes_remain_separate(self):
        empty = self.service(Source(languages=()))
        partial = self.service(Source(partial=True))
        with ThreadPoolExecutor(max_workers=2) as pool:
            a = pool.submit(empty.find_subtitle, MOVIE)
            b = pool.submit(partial.find_subtitle, MOVIE)
            self.assertIsNone(a.result(5))
            self.assertTrue(b.result(5).incomplete)
        report = self.events.report()
        self.assertEqual(report.count("| movie | search | no_valid_results | candidate_missing"), 1)
        self.assertEqual(report.count("| movie | search | partial | discovery_incomplete"), 1)
        self.assertEqual(report.count("| movie | download | partial | candidate_download_partial"), 1)


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_delivery_success_failure_and_cancellation_are_distinct(self):
        service = Mock()
        service.resolve_movie.return_value = MOVIE
        service.find_subtitle.return_value = NS(
            selected=NS(language=normalize_language("en"), provider=NS(key="subdl"),
                        candidate=NS(upstream_source="", release="Fixture")),
            data=DATA, incomplete=False)
        bot = MovieTelegram(service, clock=lambda: 0)
        events = RuntimeEvents()
        message = NS(reply_document=AsyncMock(), reply_text=AsyncMock())
        with patch("movie_telegram.runtime_events", events):
            self.assertTrue(await bot._deliver(message, None))
            message.reply_document.side_effect = RuntimeError("fixture-private-error")
            with self.assertRaises(RuntimeError):
                await bot._deliver(message, None)
            message.reply_document.side_effect = asyncio.CancelledError()
            with self.assertRaises(asyncio.CancelledError):
                await bot._deliver(message, None)
        report = events.report()
        self.assertIn("| movie | delivery | ok | bytes=", report)
        self.assertIn("| movie | delivery | failed | delivery_failed", report)
        self.assertIn("| movie | delivery | cancelled | delivery_cancelled", report)
        self.assertNotIn("fixture-private-error", report)
        self.assertNotIn("Fixture", report)
        self.assertEqual(service.find_subtitle.call_count, 3)
        self.assertEqual(message.reply_document.await_count, 3)
