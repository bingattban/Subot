"""Cross-layer acceptance fixtures; real resolver, adapters, cache, SRT and Telegram handler."""
import io
import logging
import os
import zipfile
from types import SimpleNamespace as NS
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, Mock, patch

from movie_metadata import TMDBResolver
from movie_search_service import MovieSearchService
from movie_telegram import MovieTelegram
from providers import ProviderRegistry, ProviderRateLimitError
from subtitle_providers import SubdlProvider, SubSourceProvider, WyzieProvider
from runtime_diagnostics import movie_search_configuration, render_movie_search_configuration
from runtime_safety import SecretFormatter

MOVIE_ROW={"id":42,"title":"Example","original_title":"Example","release_date":"2010-01-01","imdb_id":"tt1234567"}
EN=b"1\n00:00:01,000 --> 00:00:02,000\nOriginal English sentence.\n"
AR="1\n00:00:01,000 --> 00:00:02,000\nالجملة العربية الأصلية.\n".encode()
FR=b"1\n00:00:01,000 --> 00:00:02,000\nPhrase originale.\n"

def zipped(data):
    out=io.BytesIO()
    with zipfile.ZipFile(out,"w",compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr("movie.srt",data)
    return out.getvalue()

def update(text="Example 2010"):
    message=NS(text=text,reply_text=AsyncMock(),reply_document=AsyncMock())
    return NS(message=message,effective_chat=NS(id=1,type="private"),
              effective_user=NS(id=1),callback_query=None)

class AcceptanceTests(IsolatedAsyncioTestCase):
    def setup_bot(self, arabic=True, broken_arabic=False, rate_limited=False):
        self.meta=Mock(side_effect=lambda path,params,headers:
            {"results":[MOVIE_ROW],"total_pages":1} if path=="/3/search/movie" else MOVIE_ROW)
        resolver=TMDBResolver(api_key="fake",access_token="",transport=self.meta)
        def dl(host,path,params,headers):
            return {"status":True,"results":[{"tmdb_id":42,"imdb_id":"tt1234567","year":2010,"type":"movie"}],
                    "subtitles":[{"lang":"EN","url":"/subtitle/123.zip","release_name":"Example WEB-DL"}]}
        self.dl_search=Mock(side_effect=dl)
        self.dl_download=Mock(return_value=zipped(EN))
        subdl=SubdlProvider(api_key="fake",transport=self.dl_search,download_transport=self.dl_download)
        def ss(host,path,params,headers):
            if path.endswith("movies/search"):
                return {"data":[{"movieId":9,"imdbId":"tt1234567","releaseYear":2010,"type":"movie"}]}
            return {"data":[{"subtitleId":15,"movieId":9,"language":"French","releaseInfo":"Example BluRay"}],
                    "pagination":{"totalPages":1}}
        self.ss_search=Mock(side_effect=ss)
        self.ss_download=Mock(return_value=FR)
        subsource=SubSourceProvider(api_key="fake",transport=self.ss_search,download_transport=self.ss_download)
        row={"id":"123","source":"charlie","language":"ar","media":"Example","format":"srt",
             "ai":False,"release":"Example BluRay","url":"https://sub.wyzie.io/c/abc/id/123?tok=synthetic"}
        self.wy_search=Mock(return_value=[row] if arabic else [])
        if rate_limited:
            self.wy_search.side_effect=ProviderRateLimitError("private response")
        self.wy_download=Mock(return_value=b"<html>error</html>" if broken_arabic else AR)
        wyzie=WyzieProvider(api_key="fake",transport=self.wy_search,all_sources=False,download_transport=self.wy_download)
        self.bot=MovieTelegram(MovieSearchService(resolver,ProviderRegistry([subdl,subsource,wyzie])))
        self.env=patch.dict(os.environ,{"MOVIE_SEARCH_ENABLED":"1"})
        self.env.start()
        self.addCleanup(self.env.stop)

    async def search(self):
        u=update()
        sent=[]
        async def capture(**kw):
            sent.append((kw["document"].read(),kw["filename"],kw["caption"]))
        u.message.reply_document.side_effect=capture
        await self.bot.handle(u,None)
        self.assertEqual(len(sent),1)
        return sent[0]

    async def test_global_arabic_original_bytes(self):
        self.setup_bot()
        data,name,caption=await self.search()
        self.assertEqual(data,AR)
        self.assertTrue(name.endswith("[ar].srt"))
        self.assertIn("wyzie / charlie",caption)
        self.assertEqual(self.ss_search.call_count,2)
        self.assertEqual(self.dl_search.call_count,2)
        self.wy_download.assert_called_once()
        self.dl_download.assert_not_called()
        self.ss_download.assert_not_called()

    async def test_no_arabic_english_beats_french_and_remains_original(self):
        self.setup_bot(arabic=False)
        data,name,caption=await self.search()
        self.assertEqual(data,EN)
        self.assertTrue(name.endswith("[en].srt"))
        self.assertIn("English",caption)
        self.ss_download.assert_not_called()

    async def test_invalid_arabic_fallback_not_cached(self):
        self.setup_bot(broken_arabic=True)
        for _ in range(2):
            data,name,caption=await self.search()
            self.assertEqual(data,EN)
            self.assertIn("لم يكتمل",caption)
        self.assertEqual(self.wy_download.call_count,2)
        self.assertEqual(self.dl_download.call_count,2)

    async def test_quota_failure_not_misrepresented_as_complete(self):
        self.setup_bot(rate_limited=True)
        data,name,caption=await self.search()
        self.assertEqual(data,EN)
        self.assertIn("لم يكتمل",caption)
        self.assertNotIn("private response",caption)

    async def test_complete_repeated_query_uses_verified_cache(self):
        self.setup_bot()
        first=await self.search()
        second=await self.search()
        self.assertEqual(first,second)
        self.assertEqual(self.meta.call_count,2)
        self.assertEqual(self.dl_search.call_count,2)
        self.wy_download.assert_called_once()

    async def test_feature_off_never_calls_services(self):
        self.setup_bot()
        with patch.dict(os.environ,{"MOVIE_SEARCH_ENABLED":"0"}):
            u=update()
            await self.bot.handle(u,None)
        self.meta.assert_not_called()
        u.message.reply_document.assert_not_awaited()

class ConfigurationTests(TestCase):
    def test_default_off_and_no_keys(self):
        state=movie_search_configuration({})
        self.assertFalse(any(state.values()))

    def test_only_configured_status_not_credentials(self):
        env={"MOVIE_SEARCH_ENABLED":"1","TMDB_ACCESS_TOKEN":"synthetic-private-token",
             "SUBDL_API_KEY":"synthetic-subdl-key","WYZIE_ALL_SOURCES":"1"}
        state=movie_search_configuration(env)
        self.assertTrue(state["metadata"])
        self.assertTrue(state["subdl"])
        self.assertFalse(state["subsource"])
        msg=render_movie_search_configuration(env)
        self.assertNotIn("synthetic",msg)
        self.assertIn("وجود المفتاح لا يثبت",msg)

    def test_enabled_but_missing_metadata(self):
        self.assertIn("غير مكتملة",render_movie_search_configuration(
            {"MOVIE_SEARCH_ENABLED":"1","WYZIE_API_KEY":"fake"}))

    def test_signed_query_secret_redacted(self):
        record=logging.LogRecord("test",logging.ERROR,"",1,
                                  "https://sub.wyzie.io/c/abc/id/123?tok=synthetic-secret",(),None)
        self.assertNotIn("synthetic-secret",SecretFormatter("%(message)s").format(record))
