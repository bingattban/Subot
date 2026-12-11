"""Subtis additive provider contract using the published title/list schema."""
from copy import deepcopy
from unittest import TestCase
from unittest.mock import Mock, patch
from subtitle_providers import (SubtisProvider, build_provider_registry, subtis_configured,
                                _subtis_api_path, _subtis_storage_target, _subtis_download)
from providers import MovieIdentity, SubtitleCandidate, ProviderRegistry, ProviderError
from runtime_diagnostics import render_movie_search_configuration

# Synthetic provider-owned host placeholder; tests never perform network IO.
HOST = "abcdefghijklmnopqrst.supabase.co"
ENV = {"MOVIE_SEARCH_ENABLED":"1","SUBTIS_ENABLED":"1","SUBTIS_STORAGE_HOST":HOST}
MOVIE = MovieIdentity("Fixture Movie",2010,123,"tt1234567")
TITLE = {"title_name":"Fixture Movie","type":"movie","year":2010,"imdb_id":"tt1234567","slug":"fixture-movie-2010"}
SUB = {"id":42,"is_valid":True,"subtitle_file_name":"Fixture.Movie.2010.srt",
       "subtitle_link":"https://api.subt.is/v1/subtitle/link/42","current_season":None,"current_episode":None}
ROW = {"subtitle":SUB,"subtitle_group":{"subtitle_group_name":"SubDivX"}}
DATA = "1\n00:00:01,000 --> 00:00:02,000\nBuenos días.\n".encode()
TARGET = "https://"+HOST+"/storage/v1/object/public/subtitles/fixture.srt?download=fixture.srt"


class SubtisTests(TestCase):
    def setUp(self):
        self.titles = {"total":1,"results":[deepcopy(TITLE)]}
        self.listing = {"title":deepcopy(TITLE),"total":1,"results":[deepcopy(ROW)]}
        self.transport = Mock(side_effect=lambda host,path,params,headers:
                              self.titles if path.startswith("/v1/titles/search/") else self.listing)
        self.transfer = Mock(return_value=DATA)
        self.provider = SubtisProvider(ENV,self.transport,self.transfer)

    def test_registered_but_disabled_until_host_confirmed(self):
        self.assertIn("subtis",[p.key for p in build_provider_registry().providers])
        for env in ({},dict(ENV,SUBTIS_STORAGE_HOST=""),dict(ENV,SUBTIS_STORAGE_HOST="example.com"),
                    dict(ENV,WYZIE_ALL_SOURCES="1"),dict(ENV,SUBTIS_ENABLED="0")):
            self.assertFalse(SubtisProvider(env).configured())
        self.assertTrue(subtis_configured(ENV))
        self.assertNotIn(HOST,render_movie_search_configuration(ENV))

    def test_additive_search_preserves_global_language_priority(self):
        arabic=Mock()
        arabic.key="arabic"
        arabic.configured.return_value=True
        arabic.search.return_value=[SubtitleCandidate(MOVIE,"ar","a")]
        result=ProviderRegistry([self.provider,arabic]).search(MOVIE)
        self.assertEqual([x.language.code for x in result.candidates],["ar","es"])
        arabic.search.assert_called_once_with(MOVIE)
        self.assertEqual(self.transport.call_count,2)

    def test_identity_missing_wrong_or_ambiguous_rejected(self):
        for changes in ({"imdb_id":"tt9999999"},{"imdb_id":None},{"year":2011},{"type":"tv"},{"slug":"../bad"}):
            self.titles["results"]=[dict(TITLE,**changes)]
            self.transport.reset_mock()
            self.assertFalse(self.provider.search(MOVIE).candidates)
            self.transport.assert_called_once()
        self.titles["results"]=[TITLE,dict(TITLE,slug="other")]
        self.titles["total"]=2
        self.assertEqual(self.provider.search(MOVIE).detail,"subtis_title_ambiguous")
        self.titles["results"]=[TITLE]
        self.titles["total"]=1
        self.listing["title"]=dict(TITLE,imdb_id="tt9999999")
        with self.assertRaises(ProviderError):
            self.provider.search(MOVIE)

    def test_filters_duplicate_sources_and_invalid_rows(self):
        bad=[
            dict(ROW,subtitle_group={"subtitle_group_name":"SubDL"}),
            dict(ROW,subtitle=dict(SUB,id=43,is_valid=False)),
            dict(ROW,subtitle=dict(SUB,current_episode=2)),
            dict(ROW,subtitle=dict(SUB,language="en")),
            dict(ROW,subtitle=dict(SUB,ai_translated=True)),
            dict(ROW,subtitle=dict(SUB,subtitle_link="https://example.com/42")),
            dict(ROW,subtitle=dict(SUB,subtitle_file_name="film.zip")),
        ]
        self.listing["results"]=[ROW,deepcopy(ROW),*bad]
        self.listing["total"]=len(self.listing["results"])
        batch=self.provider.search(MOVIE)
        self.assertEqual([x.subtitle_id for x in batch.candidates],["42"])

    def test_revalidates_before_download_and_preserves_payload_checks(self):
        candidate=self.provider.search(MOVIE).candidates[0]
        self.assertEqual(self.provider.download(candidate),DATA)
        self.transfer.assert_called_once_with("42",HOST)
        self.listing["results"]=[]
        with self.assertRaises(ProviderError):
            self.provider.download(candidate)
        self.transfer.assert_called_once()

    def test_only_fixed_metadata_and_approved_storage_paths(self):
        self.assertTrue(_subtis_api_path("/v1/titles/search/Fixture%20Movie"))
        self.assertTrue(_subtis_api_path("/v1/subtitles/movie/fixture-movie-2010"))
        for p in ("/v1/titles/search/%2Fetc","/v1/titles/search/..",
                  "/v1/titles/search/a?x=y","/v1/subtitles/movie/../bad","/v1/subtitles/movie/a?x=y"):
            self.assertFalse(_subtis_api_path(p))
        self.assertEqual(_subtis_storage_target(TARGET,HOST),
                         "/storage/v1/object/public/subtitles/fixture.srt?download=fixture.srt")
        for url in (TARGET.replace(HOST,"example.com"), TARGET.replace("https:","http:"),
                    TARGET.replace("fixture.srt","%2e%2e%2fsecret.srt",1),TARGET+"&token=abc",
                    TARGET.replace("/subtitles/","/other/"),TARGET+"#fragment"):
            with self.subTest(url=url),self.assertRaises(ProviderError):
                _subtis_storage_target(url,HOST)

    @patch("subtitle_providers.http.client.HTTPSConnection")
    def test_transfer_only_one_approved_redirect(self,connection):
        first,second=Mock(),Mock()
        connection.side_effect=[first,second]
        a,b=first.getresponse.return_value,second.getresponse.return_value
        a.status=302
        a.getheader.side_effect=lambda k: TARGET if k=="Location" else None
        b.status=200
        b.getheader.side_effect=lambda k: str(len(DATA)) if k=="Content-Length" else None
        b.read.return_value=DATA
        self.assertEqual(_subtis_download("42",HOST),DATA)
        self.assertEqual([c.args[0] for c in connection.call_args_list],["api.subt.is",HOST])
        first.close.assert_called_once()
        second.close.assert_called_once()
        connection.reset_mock()
        connection.side_effect=[first]
        a.getheader.side_effect=lambda k:"https://example.com/file.srt"
        with self.assertRaises(ProviderError):
            _subtis_download("42",HOST)
        connection.assert_called_once()

    def test_incomplete_titles_never_request_listing(self):
        for total in (None, 0, 2, True, "invalid"):
            with self.subTest(total=total):
                self.titles["total"] = total
                self.transport.reset_mock()
                batch = self.provider.search(MOVIE)
                self.assertEqual(batch.detail, "subtis_titles_incomplete")
                self.assertTrue(batch.incomplete)
                self.assertFalse(batch.candidates)
                self.transport.assert_called_once()
        self.titles["total"] = 2
        self.titles["results"] = [TITLE, None]
        self.transport.reset_mock()
        self.assertEqual(self.provider.search(MOVIE).detail,"subtis_titles_incomplete")
        self.transport.assert_called_once()

    def test_missing_and_unmatched_identity_are_distinct(self):
        self.assertEqual(self.provider.search(MovieIdentity("Fixture Movie",2010,123,None)).detail,
                         "subtis_identity_missing")
        self.transport.assert_not_called()
        self.titles["results"]=[dict(TITLE,imdb_id="tt9999999")]
        self.assertEqual(self.provider.search(MOVIE).detail,"subtis_title_unmatched")
        self.transport.assert_called_once()

    def test_listing_partial_retains_verified_candidates_and_safe_detail(self):
        from runtime_safety import RuntimeEvents
        events = RuntimeEvents()
        self.listing["total"]=2
        with patch("providers.runtime_events",events):
            result=ProviderRegistry([self.provider]).search(MOVIE)
        self.assertTrue(result.incomplete)
        self.assertEqual(len(result.candidates),1)
        self.assertEqual(dict(result.details)["subtis"],"subtis_listing_partial")
        self.assertIn("subtis_listing_partial",events.report())
        self.assertNotIn(HOST,events.report())
        self.assertNotIn(MOVIE.title,events.report())

    def test_download_refuses_incomplete_identity_on_revalidation(self):
        candidate=self.provider.search(MOVIE).candidates[0]
        self.titles["total"]=2
        self.transport.reset_mock()
        with self.assertRaises(ProviderError):
            self.provider.download(candidate)
        self.transport.assert_called_once()
        self.transfer.assert_not_called()
