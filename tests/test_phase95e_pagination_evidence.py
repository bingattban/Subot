"""Offline checks for partial provider pagination; no live requests."""
from unittest import TestCase
from unittest.mock import patch

from providers import MovieIdentity, ProviderRegistry
from subtitle_providers import OpenSubtitlesProvider


class OpenSubtitlesPaginationEvidenceTests(TestCase):
    def setUp(self):
        self.movie = MovieIdentity("Fixture", 2010, 123, "tt1234567")
        self.provider = OpenSubtitlesProvider("test", "test", "test")
        self.provider._enabled = True

    def row(self, number=1):
        return {"attributes": {
            "feature_details": {"feature_type":"movie", "imdb_id":1234567,
                                "tmdb_id":123, "year":2010},
            "language":"ar", "files":[{"file_id":number}],
        }}

    def search(self, responses):
        with patch.object(self.provider, "_request", side_effect=responses) as request:
            outcome = ProviderRegistry([self.provider]).search(self.movie)
            return outcome, request.call_count

    def test_missing_pagination_retains_candidates_and_is_partial(self):
        for data in ({"data":[self.row()]}, [self.row()]):
            with self.subTest(data=data):
                outcome, calls = self.search([data, {"data":[], "total_pages":0}])
                self.assertTrue(outcome.incomplete)
                self.assertEqual(len(outcome.candidates),1)
                self.assertEqual(dict(outcome.details)["opensubtitles"],"pagination_unknown")
                self.assertEqual(calls,2)

    def test_contradictory_pagination_never_claims_completion(self):
        for data in ({"data":[self.row()], "total_pages":0},
                     {"data":[self.row()], "total_pages":1, "page":2},
                     {"data":[], "total_pages":2}):
            with self.subTest(data=data):
                outcome, calls = self.search([data, {"data":[], "total_pages":0}])
                self.assertTrue(outcome.incomplete)
                self.assertEqual(dict(outcome.details)["opensubtitles"],"pagination_inconsistent")
                self.assertEqual(calls,2)

    def test_page_limit_keeps_existing_request_budget(self):
        responses = [{"data":[self.row(i)], "total_pages":4, "page":i}
                     for i in range(1,4)]
        outcome, calls = self.search(responses + [{"data":[], "total_pages":0}])
        self.assertTrue(outcome.incomplete)
        self.assertEqual(len(outcome.candidates),3)
        self.assertEqual(dict(outcome.details)["opensubtitles"],"page_limit")
        self.assertEqual(calls,4)

    def test_consistent_terminal_pages_do_not_report_partial(self):
        outcome, calls = self.search([{"data":[self.row()], "page":1, "total_pages":1},
                                      {"data":[], "page":1, "total_pages":0}])
        self.assertFalse(outcome.incomplete)
        self.assertEqual(len(outcome.candidates),1)
        self.assertEqual(outcome.details, ())
        self.assertEqual(calls,2)
