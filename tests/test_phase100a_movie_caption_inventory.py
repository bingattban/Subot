"""Strict movie inventory using the existing provider registry; no network."""
from unittest import TestCase
from unittest.mock import Mock

from language_policy import STRICT_POLICY, STRICT_PRIORITY
from media_contracts import CandidateKind, SourceStatus
from movie_search_service import (MAX_MOVIE_CAPTION_CANDIDATES, MovieInventoryError,
                                  MovieSearchService, collect_movie_captions)
from providers import (MovieIdentity, ProviderBatch, ProviderConfigError, ProviderError,
                       ProviderRegistry, RankedCandidate, SearchOutcome,
                       SubtitleCandidate, SubtitleProvider, normalize_language)

MOVIE = MovieIdentity("fixture-private-title", 2020, 123)
OTHER = MovieIdentity("different", 2020, 456)


def candidate(tag, key, **fields):
    return SubtitleCandidate(fields.pop("movie", MOVIE), tag, key, **fields)


class FixtureProvider(SubtitleProvider):
    def __init__(self, key, found, enabled=True):
        self.key = key
        self.found = found
        self.enabled = enabled
        self.calls = 0
        self.download = Mock(side_effect=AssertionError("unexpected download"))

    def configured(self):
        return self.enabled

    def search(self, movie):
        self.calls += 1
        if isinstance(self.found, Exception):
            raise self.found
        return self.found

    def download(self, candidate):
        raise AssertionError("unexpected download")


def service(*providers):
    return MovieSearchService(resolver=Mock(), registry=ProviderRegistry(providers), cache=Mock())


class MovieCaptionInventoryTests(TestCase):
    def test_all_neighboring_languages_and_exact_raw_tags(self):
        tags = ("pt", "fil", "ja", "ko", "zh-Hant-TW", "ru", "es", "de", "fr", "en", "ar")
        first = FixtureProvider("first", [candidate(tag, str(i)) for i, tag in enumerate(tags[:-1])])
        second = FixtureProvider("second", [candidate("ar", "fixture-private-id")])
        result = service(first, second).inventory_movie_subtitles(MOVIE)
        self.assertEqual(tuple(row.language.group for row in result.tracks), STRICT_PRIORITY)
        self.assertEqual(result.tracks[6].language.script, "Hant")
        self.assertEqual(result.tracks[6].language.region, "TW")
        self.assertEqual(result.tracks[0].ranked.candidate.subtitle_id, "fixture-private-id")
        self.assertEqual(result.policy, STRICT_POLICY)
        self.assertIs(result.status, SourceStatus.COMPLETE)
        self.assertTrue(all(row.kind is CandidateKind.UNKNOWN for row in result.tracks))
        self.assertEqual((first.calls, second.calls), (1, 1))
        first.download.assert_not_called()
        second.download.assert_not_called()

    def test_fair_provider_queues_within_language_before_lower_language(self):
        a = FixtureProvider("a", [candidate("ar", "a1", downloads=100), candidate("ar", "a2", downloads=99),
                                  candidate("en", "a3", downloads=10000)])
        b = FixtureProvider("b", [candidate("ar", "b1")])
        result = service(a, b).inventory_movie_subtitles(MOVIE)
        self.assertEqual([row.ranked.candidate.subtitle_id for row in result.tracks],
                         ["a1", "b1", "a2", "a3"])

    def test_partial_and_failed_provider_remain_partial(self):
        for failed in (ProviderBatch((), True, "page_limit"), ProviderError("fixture-private-error")):
            with self.subTest():
                a = FixtureProvider("a", failed)
                b = FixtureProvider("b", [candidate("en", "ok")])
                result = service(a, b).inventory_movie_subtitles(MOVIE)
                self.assertIs(result.status, SourceStatus.PARTIAL)
                self.assertEqual([row.language.group for row in result.tracks], ["en"])

    def test_complete_empty_and_unconfigured_are_distinct(self):
        a = FixtureProvider("a", [])
        b = FixtureProvider("b", [candidate("ar", "x")], enabled=False)
        result = service(a, b).inventory_movie_subtitles(MOVIE)
        self.assertEqual(result.tracks, ())
        self.assertIs(result.status, SourceStatus.COMPLETE)
        self.assertEqual(b.calls, 0)
        with self.assertRaises(ProviderConfigError):
            service(b).inventory_movie_subtitles(MOVIE)

    def test_existing_registry_identity_and_duplicate_checks_preserved(self):
        a = FixtureProvider("a", [candidate("ar", "wrong", movie=OTHER),
                                   candidate("ar", "same"), candidate("ar", "same"),
                                   candidate("und", "unknown"), candidate("ar", "")])
        result = service(a).inventory_movie_subtitles(MOVIE)
        self.assertEqual([row.ranked.candidate.subtitle_id for row in result.tracks], ["same"])

    def test_inconsistent_evidence_is_not_admitted(self):
        p = FixtureProvider("a", [])
        invalid = RankedCandidate(p, candidate("ar", "x"), normalize_language("en"))
        result = collect_movie_captions(MOVIE, SearchOutcome((invalid,), (), False))
        self.assertIs(result.status, SourceStatus.PARTIAL)
        self.assertEqual(result.skipped, 1)
        self.assertEqual(result.tracks, ())
        wrong = RankedCandidate(p, candidate("ar", "x", movie=OTHER), normalize_language("ar"))
        with self.assertRaisesRegex(MovieInventoryError, "^movie_inventory_identity$"):
            collect_movie_captions(MOVIE, SearchOutcome((wrong,), (), False))

    def test_limit_fails_without_truncation(self):
        p = FixtureProvider("a", [])
        row = RankedCandidate(p, candidate("en", "x"), normalize_language("en"))
        with self.assertRaisesRegex(MovieInventoryError, "^movie_inventory_limit$"):
            collect_movie_captions(MOVIE, SearchOutcome((row,) * (MAX_MOVIE_CAPTION_CANDIDATES + 1), (), False))

    def test_cancel_before_search_and_after_search(self):
        p = FixtureProvider("a", [candidate("ar", "x")])
        s = service(p)
        with self.assertRaisesRegex(MovieInventoryError, "^movie_inventory_cancelled$"):
            s.inventory_movie_subtitles(MOVIE, cancelled=lambda: True)
        self.assertEqual(p.calls, 0)
        with self.assertRaisesRegex(MovieInventoryError, "^movie_inventory_cancelled$"):
            s.inventory_movie_subtitles(MOVIE, cancelled=Mock(side_effect=[False, True]))
        self.assertEqual(p.calls, 1)
        p.download.assert_not_called()

    def test_private_fields_and_legacy_cache_untouched(self):
        p = FixtureProvider("a", [candidate("ar-SA", "fixture-private-id", release="fixture-private-release")])
        s = service(p)
        result = s.inventory_movie_subtitles(MOVIE)
        for obj in (result, result.tracks[0], result.diagnostic_fields(), result.tracks[0].diagnostic_fields()):
            self.assertNotIn("fixture-private", repr(obj))
            self.assertNotIn("ar-SA", repr(obj))
        s.cache.get_or_load.assert_not_called()
        p.download.assert_not_called()
