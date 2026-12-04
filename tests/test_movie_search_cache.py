"""Deterministic cache and movie-search tests without actual provider calls."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
import unittest
from unittest.mock import Mock
from movie_search_cache import BoundedCache, SearchBusy
from movie_search_service import MovieSearchService, SUCCESS_TTL, EMPTY_TTL
from movie_metadata import MovieChoice, MovieMatches
from providers import (MovieIdentity, MovieQuery, ProviderRegistry, SubtitleProvider,
                       SubtitleCandidate, ProviderBatch, ProviderError)

MOVIE=MovieIdentity("Example",2010,42,"tt1234567")
CHOICE=MovieChoice(42,"Example","Example",2010)
MATCH=MovieMatches((CHOICE,),CHOICE,False)
DATA=b"1\n00:00:01,000 --> 00:00:02,000\nHello\n"

class Clock:
    now=0
    def __call__(self): return self.now

class Source(SubtitleProvider):
    key="fake"
    def __init__(self, results=True, incomplete=False):
        self.results=results
        self.incomplete=incomplete
        self.searches=0
        self.downloads=0
    def configured(self): return True
    def search(self,movie):
        self.searches+=1
        rows=(SubtitleCandidate(movie,"en","one"),) if self.results else ()
        return ProviderBatch(rows,self.incomplete)
    def download(self,candidate):
        self.downloads+=1
        return DATA

class CacheTests(unittest.TestCase):
    def test_ttl_expiration(self):
        clock=Clock()
        cache=BoundedCache(clock=clock)
        loader=Mock(side_effect=[1,2])
        self.assertEqual(cache.get_or_load("a",loader,lambda x:(5,1)),1)
        clock.now=4
        self.assertEqual(cache.get_or_load("a",loader,lambda x:(5,1)),1)
        clock.now=5
        self.assertEqual(cache.get_or_load("a",loader,lambda x:(5,1)),2)
        self.assertEqual(loader.call_count,2)

    def test_lru_and_byte_budget(self):
        cache=BoundedCache(max_entries=2,max_bytes=6)
        for k in ("a","b","a","c"):
            cache.get_or_load(k,lambda:k,lambda x:(60,3))
        self.assertEqual(cache.usage,(2,6))
        loader=Mock(return_value="new")
        self.assertEqual(cache.get_or_load("b",loader,lambda x:(60,3)),"new")
        loader.assert_called_once()

    def test_oversized_and_zero_ttl_not_cached(self):
        cache=BoundedCache(max_bytes=3)
        loader=Mock(return_value=1)
        for policy in (lambda x:(60,4),lambda x:(0,1)):
            cache.get_or_load("a",loader,policy)
            cache.get_or_load("a",loader,policy)
        self.assertEqual(loader.call_count,4)
        self.assertEqual(cache.usage,(0,0))

    def test_failed_loader_retries(self):
        cache=BoundedCache()
        loader=Mock(side_effect=[ProviderError("bad"),"ok"])
        with self.assertRaises(ProviderError):
            cache.get_or_load("a",loader,lambda x:(60,1))
        self.assertEqual(cache.get_or_load("a",loader,lambda x:(60,1)),"ok")
        self.assertEqual(loader.call_count,2)

    def test_coalescing_and_busy_limit(self):
        cache=BoundedCache(max_inflight=1)
        entered, release=Event(),Event()
        calls=[]
        def loader():
            calls.append(1)
            entered.set()
            if not release.wait(5): raise RuntimeError("Test deadline")
            return "ok"
        with ThreadPoolExecutor(max_workers=2) as pool:
            a=pool.submit(cache.get_or_load,"same",loader,lambda x:(60,1))
            try:
                self.assertTrue(entered.wait(5))
                b=pool.submit(cache.get_or_load,"same",loader,lambda x:(60,1))
                with self.assertRaises(SearchBusy):
                    cache.get_or_load("different",lambda:0,lambda x:(60,1))
            finally:
                release.set()
            self.assertEqual(a.result(5),"ok")
            self.assertEqual(b.result(5),"ok")
        self.assertEqual(len(calls),1)

    def test_expired_entries_removed_from_usage(self):
        clock=Clock()
        cache=BoundedCache(clock=clock)
        cache.get_or_load("a",lambda:1,lambda x:(1,10))
        clock.now=1
        self.assertEqual(cache.usage,(0,0))

class MovieServiceTests(unittest.TestCase):
    def setUp(self):
        self.clock=Clock()
        self.resolver=Mock()
        self.resolver.search.return_value=MATCH
        self.resolver.resolve.return_value=MOVIE
        self.source=Source()
        self.s=MovieSearchService(self.resolver,ProviderRegistry([self.source]),
                                  BoundedCache(clock=self.clock))

    def test_metadata_and_verified_identity_cached(self):
        q=MovieQuery("Example",2010)
        for _ in range(2):
            matches=self.s.search_movies(q)
            self.assertEqual(self.s.resolve_movie(matches),MOVIE)
        self.resolver.search.assert_called_once_with(q)
        self.resolver.resolve.assert_called_once()
        with self.assertRaises(ValueError):
            self.s.resolve_movie(MATCH,999)

    def test_different_year_separate_metadata_key(self):
        self.s.search_movies(MovieQuery("Example",2010))
        self.s.search_movies(MovieQuery("Example",2011))
        self.assertEqual(self.resolver.search.call_count,2)

    def test_urls_not_sent_to_metadata(self):
        with self.assertRaises(ValueError):
            self.s.search_movies(MovieQuery("https://example.com/video"))
        self.resolver.search.assert_not_called()

    def test_partial_metadata_not_cached(self):
        self.resolver.search.return_value=MovieMatches((CHOICE,),None,True)
        for _ in range(2):
            self.s.search_movies(MovieQuery("Example",2010))
        self.assertEqual(self.resolver.search.call_count,2)

    def test_complete_subtitle_cached_without_translation(self):
        a=self.s.find_subtitle(MOVIE)
        b=self.s.find_subtitle(MOVIE)
        self.assertIs(a,b)
        self.assertEqual(a.data,DATA)
        self.assertEqual(a.selected.language.code,"en")
        self.assertEqual((self.source.searches,self.source.downloads),(1,1))
        self.clock.now=SUCCESS_TTL
        self.s.find_subtitle(MOVIE)
        self.assertEqual((self.source.searches,self.source.downloads),(2,2))

    def test_empty_complete_short_ttl(self):
        self.source.results=False
        self.assertIsNone(self.s.find_subtitle(MOVIE))
        self.assertIsNone(self.s.find_subtitle(MOVIE))
        self.assertEqual(self.source.searches,1)
        self.clock.now=EMPTY_TTL
        self.source.results=True
        self.assertEqual(self.s.find_subtitle(MOVIE).data,DATA)

    def test_partial_result_not_cached(self):
        self.source.incomplete=True
        for _ in range(2):
            self.assertTrue(self.s.find_subtitle(MOVIE).incomplete)
        self.assertEqual(self.source.searches,2)

    def test_partial_empty_is_error_not_negative_cache(self):
        self.source.incomplete=True
        self.source.results=False
        for _ in range(2):
            with self.assertRaises(ProviderError):
                self.s.find_subtitle(MOVIE)
        self.assertEqual(self.source.searches,2)

    def test_failed_higher_priority_not_cached(self):
        self.source.search=lambda movie:ProviderBatch((
            SubtitleCandidate(movie,"ar","bad"),
            SubtitleCandidate(movie,"en","good")))
        self.source.download=Mock(side_effect=[ProviderError("invalid"),DATA,ProviderError("invalid"),DATA])
        for _ in range(2):
            result=self.s.find_subtitle(MOVIE)
            self.assertEqual(result.selected.language.code,"en")
            self.assertTrue(result.incomplete)
        self.assertEqual(self.source.download.call_count,4)
