"""Deterministic concurrency and download-budget regression tests."""
from threading import Barrier
from unittest import TestCase
from unittest.mock import Mock
from providers import MovieIdentity, SubtitleCandidate, ProviderRegistry, ProviderError, ProviderRateLimitError
from subtitle_download import download_best

MOVIE=MovieIdentity("Example",2010,42,"tt1234567")
DATA=b"1\n00:00:01,000 --> 00:00:02,000\nHello\n"

def source(key, languages, downloads=0):
    p=Mock()
    p.key=key
    p.configured.return_value=True
    p.search.return_value=[SubtitleCandidate(MOVIE,lang,f"{key}-{i}",downloads=downloads)
                           for i,lang in enumerate(languages)]
    p.download.return_value=DATA
    return p

class ParallelTests(TestCase):
    def test_all_three_sources_overlap_without_losing_priority(self):
        barrier=Barrier(3,timeout=5)
        sources=[source("a",["en"]),source("b",["ar"]),source("c",["fr"])]
        for p in sources:
            rows=p.search.return_value
            def search(movie,rows=rows):
                barrier.wait()
                return rows
            p.search.side_effect=search
        result=ProviderRegistry(sources).search(MOVIE)
        self.assertFalse(result.incomplete)
        self.assertEqual([x.language.code for x in result.candidates],["ar","en","fr"])
        self.assertEqual([key for key,_ in result.notes],["a","b","c"])

    def test_unexpected_adapter_failure_isolated_and_sanitized(self):
        a,b=source("a",["ar"]),source("b",["en"])
        a.search.side_effect=RuntimeError("private credential")
        result=ProviderRegistry([a,b]).search(MOVIE)
        self.assertTrue(result.incomplete)
        self.assertEqual(result.notes[0],("a","internal_error"))
        self.assertEqual(result.candidates[0].language.code,"en")
        self.assertNotIn("private credential",repr(result))

    def test_same_score_provider_order_stable(self):
        a,b=source("a",["ar"]),source("b",["ar"])
        result=ProviderRegistry([a,b]).search(MOVIE)
        self.assertEqual([x.provider.key for x in result.candidates],["a","b"])

class BudgetTests(TestCase):
    def test_other_arabic_source_before_repeated_failures(self):
        a,b=source("a",["ar"]*20,100),source("b",["ar"],1)
        a.download.side_effect=ProviderError("invalid")
        result=download_best(ProviderRegistry([a,b]).search(MOVIE))
        self.assertEqual(result.selected.provider.key,"b")
        self.assertEqual(a.download.call_count,1)
        self.assertEqual(b.download.call_count,1)
        self.assertTrue(result.incomplete)

    def test_reserve_budget_for_lower_language_when_arabic_source_fails(self):
        a,b=source("a",["ar"]*20),source("b",["en"])
        a.download.side_effect=ProviderError("invalid")
        result=download_best(ProviderRegistry([a,b]).search(MOVIE),max_attempts=4)
        self.assertEqual(a.download.call_count,3)
        self.assertEqual(b.download.call_count,1)
        self.assertEqual(result.selected.language.code,"en")
        self.assertTrue(result.incomplete)

    def test_priority_never_inverted_for_speed(self):
        a,b=source("a",["en"],1000),source("b",["ar"],0)
        result=download_best(ProviderRegistry([a,b]).search(MOVIE))
        self.assertEqual(result.selected.language.code,"ar")
        a.download.assert_not_called()

    def test_rate_limited_source_skipped_across_languages(self):
        a,b=source("a",["ar","en"]),source("b",["fr"])
        a.download.side_effect=ProviderRateLimitError("quota")
        result=download_best(ProviderRegistry([a,b]).search(MOVIE))
        self.assertEqual(a.download.call_count,1)
        self.assertEqual(result.selected.language.code,"fr")

    def test_single_provider_full_budget(self):
        a=source("a",["en"]*5)
        a.download.side_effect=[ProviderError("bad")]*3+[DATA]
        result=download_best(ProviderRegistry([a]).search(MOVIE),max_attempts=4)
        self.assertEqual(a.download.call_count,4)
        self.assertEqual(result.failed,3)

    def test_total_limit_never_exceeded(self):
        sources=[source(k,["ar"]*5) for k in ("a","b","c")]
        for p in sources:
            p.download.side_effect=ProviderError("bad")
        with self.assertRaises(ProviderError):
            download_best(ProviderRegistry(sources).search(MOVIE),max_attempts=4)
        self.assertEqual(sum(p.download.call_count for p in sources),4)
