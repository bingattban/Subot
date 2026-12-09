"""Offline Wyzie contract tests; no API calls, no signed URL retention."""
import os
import unittest
from unittest.mock import patch
from providers import MovieIdentity, ProviderRegistry, ProviderError, ProviderRateLimitError
from subtitle_providers import WyzieProvider, SubdlProvider, build_provider_registry, request_json

MOVIE = MovieIdentity("Example", 2010, 42, "tt1234567")


def row(**kw):
    data = {"id":"123", "source":"charlie", "language":"en",
            "media":"Example", "release":"Example.2010.WEB-DL",
            "fileName":"Example.srt", "format":"srt", "ai":False,
            "isHearingImpaired":False, "downloadCount":5,
            "url":"https://sub.wyzie.io/c/a/id/123?tok=synthetic-secret"}
    data.update(kw)
    return data


class WyzieTests(unittest.TestCase):
    def make(self, data, all_sources=False, key="synthetic-key"):
        self.calls = []
        def transport(host, path, params, headers):
            self.calls.append((host, path, params, headers))
            if isinstance(data, Exception):
                raise data
            return data
        return WyzieProvider(api_key=key, transport=transport, all_sources=all_sources)

    def test_documented_search_all_languages(self):
        p = self.make([row(), row(id="124", language="eo")])
        result = p.search(MOVIE)
        self.assertEqual(len(result.candidates), 2)
        self.assertFalse(result.incomplete)
        host,path,params,headers = self.calls[0]
        self.assertEqual((host,path),("sub.wyzie.io","/search"))
        self.assertEqual(params,{"id":"tt1234567","format":"srt","key":"synthetic-key"})
        self.assertNotIn("Authorization",headers)

    def test_tmdb_fallback(self):
        p=self.make([row()])
        p.search(MovieIdentity("Example",2010,42))
        self.assertEqual(self.calls[0][2]["id"],"42")

    def test_release_priority_and_source(self):
        p=self.make([row(),row(id="124",release="",fileName="Other.srt")])
        result=p.search(MOVIE)
        self.assertEqual(result.candidates[0].release,"Example.2010.WEB-DL")
        self.assertEqual(result.candidates[1].release,"Other.srt")
        self.assertEqual(result.candidates[0].upstream_source,"charlie")
        self.assertNotIn("synthetic-secret",repr(result))
        self.assertNotIn("synthetic-key",repr(result))

    def test_no_automatic_ai_subtitles(self):
        p=self.make([row(language="ar",ai=True),row(id="124",language="en")])
        result=ProviderRegistry([p]).search(MOVIE)
        self.assertEqual([x.language.code for x in result.candidates],["en"])

    def test_reject_conflicting_title_ids_year_and_episode(self):
        p=self.make([row(media="Other"),row(imdbId="tt9999999"),
                     row(tmdbId=99),row(year=2011),row(season=1,episode=2),
                     row(id="valid",language="ar")])
        result=p.search(MOVIE)
        self.assertTrue(result.incomplete)
        self.assertEqual([x.subtitle_id for x in result.candidates],["charlie:valid"])

    def test_unknown_format_or_language_is_partial(self):
        p=self.make([row(format="ass"),row(language="unknown language")])
        result=p.search(MOVIE)
        self.assertEqual(result.candidates,())
        self.assertTrue(result.incomplete)

    def test_all_sources_explicit_opt_in(self):
        p=self.make([],all_sources=True)
        self.assertFalse(p.search(MOVIE).incomplete)
        self.assertEqual(self.calls[0][2]["source"],"all")

    @patch("subtitle_providers.http.client.HTTPSConnection")
    def test_environment_registry_and_no_network(self, connection):
        env = {"SUBDL_API_KEY":"a","SUBSOURCE_API_KEY":"b",
               "WYZIE_API_KEY":"c","WYZIE_ALL_SOURCES":"1",
               "MOVIE_SEARCH_ENABLED":"1","SUBTIS_ENABLED":"1",
               "SUBTIS_STORAGE_HOST":"abcdefghijklmnopqrst.supabase.co"}
        with patch.dict(os.environ,env,clear=True):
            r=build_provider_registry()
            self.assertEqual([p.key for p in r.providers],["subdl","subsource","wyzie","opensubtitles","podnapisi","subtis"])
            self.assertTrue(all(p.configured() for p in r.providers[:3]))
            self.assertTrue(r.providers[2]._all_sources)
            self.assertFalse(r.providers[5].configured())
        with patch.dict(os.environ,dict(env,WYZIE_ALL_SOURCES="0"),clear=True):
            r=build_provider_registry()
            self.assertFalse(r.providers[2]._all_sources)
            self.assertTrue(r.providers[5].configured())
        connection.assert_not_called()

    def test_global_arabic_over_english_from_subdl(self):
        data={"status":True,"results":[{"tmdb_id":42,"type":"movie","year":2010}],
              "subtitles":[{"lang":"EN","url":"/subtitle/a.zip"}]}
        a=SubdlProvider(api_key="x",transport=lambda *args:data)
        b=self.make([row(language="ar")])
        result=ProviderRegistry([a,b]).search(MOVIE)
        self.assertEqual(result.candidates[0].language.code,"ar")
        self.assertEqual(result.candidates[0].provider.key,"wyzie")

    def test_rate_limit_partial_and_invalid_response(self):
        p=self.make(ProviderRateLimitError("private payload"))
        result=ProviderRegistry([p]).search(MOVIE)
        self.assertTrue(result.incomplete)
        self.assertEqual(result.notes,(("wyzie","rate_limited"),))
        self.assertNotIn("private payload",repr(result))
        p=self.make({"error":"bad"})
        with self.assertRaises(ProviderError):
            p.search(MOVIE)

    def test_duplicate_ids_from_distinct_sources(self):
        p=self.make([row(),row(source="oscar"),row()])
        result=ProviderRegistry([p]).search(MOVIE)
        self.assertEqual(len(result.candidates),2)

    def test_conflicting_language_for_same_id_rejected(self):
        p=self.make([row(),row(language="ar")])
        with self.assertRaises(ProviderError):
            p.search(MOVIE)

    def test_invalid_download_candidate_rejected(self):
        p=self.make([])
        with self.assertRaises(ProviderError):
            p.download(None)

    @patch("subtitle_providers.http.client.HTTPSConnection")
    def test_transport_is_host_path_specific(self, conn):
        res=conn.return_value.getresponse.return_value
        res.status=200
        res.read.return_value=b"[]"
        self.assertEqual(request_json("sub.wyzie.io","/search",{"key":"test"},{}),[])
        for host,path in (("sub.wyzie.io","/api/v1/subtitles"),
                          ("api.subdl.com","/search"),("evil.invalid","/search")):
            with self.assertRaises(ProviderError):
                request_json(host,path,{}, {})
        self.assertEqual(conn.call_count,1)
