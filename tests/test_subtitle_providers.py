import unittest
from unittest.mock import patch
from providers import MovieIdentity, ProviderRegistry, ProviderError, ProviderRateLimitError
from subtitle_providers import SubdlProvider, SubSourceProvider, request_json, MAX_JSON

MOVIE = MovieIdentity("Example", 2010, 42, "tt1234567")
def dl(lang="EN", ident=42, rows=None):
    return {"status": True, "results":[{"tmdb_id":ident,"imdb_id":"tt1234567","type":"movie","year":2010,"sd_id":9}],
            "subtitles": rows if rows is not None else [{"lang":lang,"url":"/subtitle/123-456.zip","release_name":"Example WEB-DL"}]}
def ss_movie():
    return {"data":[{"movieId":9,"imdbId":"tt1234567","releaseYear":2010,"type":"movie"}]}
def ss_subs(lang="Arabic", page_count=1):
    return {"data":[{"subtitleId":15,"movieId":9,"language":lang,"releaseInfo":["Example WEB-DL"]}],"pagination":{"totalPages":page_count}}

class AdapterTests(unittest.TestCase):
    def make(self, cls, responses):
        self.calls=[]
        pending=iter(responses)
        def transport(host,path,params,headers):
            self.calls.append((host,path,params,headers))
            value=next(pending)
            if isinstance(value,Exception):
                raise value
            return value
        return cls(api_key="synthetic",transport=transport)

    def test_subdl_grouped_languages_and_unfiltered(self):
        rows=[{"lang":"AR","url":"/subtitle/ar.zip"},{"lang":"EN","url":"/subtitle/en.zip"}]
        p=self.make(SubdlProvider,[dl(rows=rows),dl("EO")])
        batch=p.search(MOVIE)
        self.assertEqual(len(self.calls),2)
        self.assertEqual([c[2].get("languages") for c in self.calls],["AR,EN,FR,DE,ES,RU,JA",None])
        self.assertEqual({x.language for x in batch.candidates},{"AR","EN","EO"})
        self.assertFalse(batch.incomplete)
        self.assertTrue(all(c[2]["tmdb_id"]==42 and c[0]=="api.subdl.com" for c in self.calls))

    def test_subdl_wrong_first_movie_never_accepted(self):
        p=self.make(SubdlProvider,[dl(ident=99)]*9)
        batch=p.search(MOVIE)
        self.assertEqual(batch.candidates,())
        self.assertTrue(batch.incomplete)

    def test_subdl_external_url_and_wrong_title_id_rejected(self):
        bad=[{"lang":"AR","url":"https://evil.invalid/x.zip"},{"lang":"AR","url":"/subtitle/a.zip","subdl_id":99}]
        p=self.make(SubdlProvider,[dl(rows=bad)]*4)
        self.assertEqual(p.search(MOVIE).candidates,())

    def test_subdl_subtitle_id_is_not_movie_id(self):
        p=self.make(SubdlProvider,[dl(rows=[{"lang":"AR","url":"/subtitle/a.zip","sd_id":99,"subdl_id":9}])]+[dl(rows=[])]*1)
        result=p.search(MOVIE)
        self.assertEqual(len(result.candidates),1)
        self.assertEqual(result.candidates[0].subtitle_id,"/subtitle/a.zip")

    def test_subdl_episode_not_accepted_as_movie(self):
        p=self.make(SubdlProvider,[dl(rows=[{"lang":"AR","url":"/subtitle/a.zip","season":1,"episode":2}])]+[dl(rows=[])]*3)
        self.assertEqual(p.search(MOVIE).candidates,())

    def test_subdl_documented_title_miss(self):
        p=self.make(SubdlProvider,[{"status":False,"error":"can't find movie or tv"}]*4)
        result=p.search(MOVIE)
        self.assertEqual(result.candidates,())
        self.assertFalse(result.incomplete)

    def test_subdl_cap_is_partial(self):
        rows=[{"lang":"AR","url":f"/subtitle/{i}.zip"} for i in range(30)]
        p=self.make(SubdlProvider,[dl(rows=rows)]+[dl(rows=[])]*8)
        result=ProviderRegistry([p]).search(MOVIE)
        self.assertEqual(len(self.calls),9)
        self.assertTrue(result.incomplete)
        self.assertEqual(len(result.candidates),30)

    def test_subdl_saturated_group_recovers_hidden_arabic(self):
        rows=[{"lang":"EN","url":f"/subtitle/{i}.zip"} for i in range(30)]
        p=self.make(SubdlProvider,[dl(rows=rows),dl("AR")]+[dl(rows=[])]*7)
        batch=p.search(MOVIE)
        self.assertIn("AR",{c.language for c in batch.candidates})
        self.assertEqual(len(self.calls),9)
        self.assertTrue(batch.incomplete)

    def test_subdl_failed_group_retries_individual_languages(self):
        p=self.make(SubdlProvider,[ProviderError("group"),dl("AR")]+[dl(rows=[])]*7)
        batch=p.search(MOVIE)
        self.assertEqual(len(self.calls),9)
        self.assertEqual(batch.candidates[0].language,"AR")
        self.assertTrue(batch.incomplete)

    def test_subdl_rate_limit_retains_earlier_candidates(self):
        p=self.make(SubdlProvider,[dl("AR"),ProviderRateLimitError("quota")])
        self.assertTrue(p.search(MOVIE).incomplete)
        self.assertEqual(len(self.calls),2)

    def test_subsource_verified_identity_and_header_key(self):
        p=self.make(SubSourceProvider,[ss_movie(),ss_subs()])
        result=p.search(MOVIE)
        self.assertEqual(len(result.candidates),1)
        self.assertFalse(result.incomplete)
        self.assertEqual(self.calls[0][2]["imdb"],MOVIE.imdb_id)
        self.assertEqual(self.calls[1][2]["movieId"],"9")
        self.assertTrue(all(c[3]["X-API-Key"]=="synthetic" and "api_key" not in c[2] for c in self.calls))

    def test_subsource_wrong_movie_is_rejected(self):
        p=self.make(SubSourceProvider,[{"data":[{"movieId":9,"imdbId":"tt9999999","releaseYear":2010}]}])
        self.assertEqual(p.search(MOVIE).candidates,())
        self.assertEqual(len(self.calls),1)

    def test_subsource_imdb_scoped_title_year_without_echoed_id(self):
        row={"movieId":9,"title":"Example","releaseYear":"2010"}
        p=self.make(SubSourceProvider,[{"data":[row]},ss_subs()])
        self.assertEqual(len(p.search(MOVIE).candidates),1)
        self.assertEqual(self.calls[1][2]["limit"],100)

    def test_subsource_idless_wrong_year_title_season_and_conflict(self):
        for row in ({"title":"Other","releaseYear":2010},
                    {"title":"Example","releaseYear":2011},
                    {"title":"Example","releaseYear":2010,"seasonNumber":1},
                    {"title":"Example","releaseYear":2010,"imdbId":"tt9999999"}):
            with self.subTest(row=row):
                p=self.make(SubSourceProvider,[{"data":[dict(row,movieId=9)]}])
                self.assertEqual(p.search(MOVIE).candidates,())

    def test_subsource_no_external_id_in_text_search_not_accepted(self):
        p=self.make(SubSourceProvider,[{"data":[{"movieId":9,"title":"Example","releaseYear":2010}]}])
        self.assertEqual(p.search(MovieIdentity("Example",2010,42)).candidates,())

    def test_subsource_pagination(self):
        page2=ss_subs("French",2)
        page2["data"][0]["subtitleId"]=16
        p=self.make(SubSourceProvider,[ss_movie(),ss_subs("English",2),page2])
        result=p.search(MOVIE)
        self.assertEqual(len(result.candidates),2)
        self.assertFalse(result.incomplete)
        self.assertEqual([c[2]["page"] for c in self.calls[1:]],[1,2])

    def test_subsource_unknown_pagination_partial(self):
        p=self.make(SubSourceProvider,[ss_movie(),{"data":ss_subs()["data"]}])
        self.assertTrue(p.search(MOVIE).incomplete)

    def test_global_arabic_precedes_english(self):
        a=SubdlProvider(api_key="x",transport=lambda *args:dl("EN"))
        b=self.make(SubSourceProvider,[ss_movie(),ss_subs("Arabic")])
        result=ProviderRegistry([a,b]).search(MOVIE)
        self.assertEqual(result.candidates[0].language.code,"ar")
        self.assertEqual(result.candidates[0].provider.key,"subsource")

    def test_invalid_download_and_keys_optional(self):
        for cls in (SubdlProvider,SubSourceProvider):
            p=cls(api_key="")
            self.assertFalse(p.configured())
            with self.assertRaises(ProviderError):
                p.download(None)

    @patch("subtitle_providers.http.client.HTTPSConnection")
    def test_no_redirect_and_bounded_json(self, conn):
        res=conn.return_value.getresponse.return_value
        res.status=302
        with self.assertRaises(ProviderError):
            request_json("api.subdl.com","/api/v1/subtitles",{}, {})
        self.assertEqual(conn.return_value.request.call_count,1)
        res.status=200
        res.read.return_value=b"x"*(MAX_JSON+1)
        with self.assertRaises(ProviderError):
            request_json("api.subdl.com","/api/v1/subtitles",{}, {})
        with self.assertRaises(ProviderError):
            request_json("evil.invalid","/api/v1/subtitles",{}, {})

    def test_subdl_unpacked_direct_srt_and_verified_parent(self):
        row={"language":"AR","url":"/subtitle/123.zip","unpack_files":[
             {"language":"AR","format":"srt","url":"/subtitle/123/file1"},
             {"language":"EN","format":"srt","url":"/subtitle/123/file2"},
             {"language":"AR","format":"srt","url":"/subtitle/123/file3","episode":1}]}
        p=self.make(SubdlProvider,[dl(rows=[row]),dl(rows=[])])
        found=p.search(MOVIE)
        self.assertEqual([x.subtitle_id for x in found.candidates],["/subtitle/123/file1"])
        self.assertEqual(self.calls[0][2]["unpack"],1)

    @patch("subtitle_providers.http.client.HTTPSConnection")
    def test_wyzie_documented_empty_404_not_provider_failure(self,conn):
        res=conn.return_value.getresponse.return_value
        res.status=404
        res.read.return_value=b'{"code":404,"message":"No subtitles found"}'
        self.assertEqual(request_json("sub.wyzie.io","/search",{},{}),[])
        res.read.return_value=b'{"code":404,"message":"Unknown endpoint"}'
        with self.assertRaises(ProviderError):
            request_json("sub.wyzie.io","/search",{},{})

    def test_subdl_canonicalizes_absolute_and_relative_download_paths(self):
        rows=[{"language":"AR","lang":"Arabic","url":"https://dl.subdl.com/subtitle/123.zip"},
              {"language":"EN","url":"subtitle/456.zip"}]
        p=self.make(SubdlProvider,[dl(rows=rows),dl(rows=[])])
        found=p.search(MOVIE)
        self.assertEqual({x.subtitle_id for x in found.candidates},{"/subtitle/123.zip","/subtitle/456.zip"})
        self.assertEqual({x.language for x in found.candidates},{"AR","EN"})

    def test_subdl_movie_upload_default_episode_with_single_direct_srt(self):
        row={"language":"AR","season":1,"episode":1,"episode_from":1,"episode_end":1,
             "url":"/subtitle/123.zip","unpack_files":[{"language":"AR","format":"srt",
             "name":"Example.2010.WEB-DL.srt","season":1,"episode":1,"file_n_id":"file123",
             "url":"https://dl.subdl.com/subtitle/parent/file123"}]}
        p=self.make(SubdlProvider,[dl(rows=[row]),dl(rows=[])])
        self.assertEqual([x.subtitle_id for x in p.search(MOVIE).candidates],["/subtitle/parent/file123"])

    def test_subdl_rejects_episode_markers_packs_and_conflicting_languages(self):
        safe={"language":"AR","format":"srt","name":"Example.2010.srt","season":1,"episode":1,
              "url":"/subtitle/parent/file123"}
        base={"language":"AR","season":1,"episode":1,"url":"/subtitle/123.zip","unpack_files":[safe]}
        rows=[dict(base,full_season=True),dict(base,episode_end=2),dict(base,ai_translated=True),
              dict(base,unpack_files=[dict(safe,name="Example.S01E01.srt")]),
              dict(base,unpack_files=[safe,dict(safe,url="/subtitle/parent/other")]),
              {"lang":"English","language":"AR","url":"/subtitle/conflict.zip"}]
        p=self.make(SubdlProvider,[dl(rows=rows)]+[dl(rows=[])]*3)
        self.assertEqual(p.search(MOVIE).candidates,())

    def test_subdl_untrusted_urls_never_accepted(self):
        rows=[{"language":"AR","url":url} for url in (
            "https://evil.invalid/subtitle/123.zip","https://dl.subdl.com.evil.invalid/subtitle/123.zip",
            "https://dl.subdl.com/subtitle/123.zip?secret=x","/subtitle/../123.zip",
            "http://dl.subdl.com/subtitle/123.zip")]
        p=self.make(SubdlProvider,[dl(rows=rows)]+[dl(rows=[])]*3)
        self.assertEqual(p.search(MOVIE).candidates,())

    def test_subdl_inherits_known_parent_language_only_when_missing(self):
        row={"language":"AR","url":"/subtitle/123.zip","unpack_files":[
            {"format":"srt","url":"/subtitle/parent/file123"}]}
        p=self.make(SubdlProvider,[dl(rows=[row]),dl(rows=[])])
        found=p.search(MOVIE)
        self.assertEqual([(x.language,x.subtitle_id) for x in found.candidates],[("AR","/subtitle/parent/file123")])

class SignedPathTests(unittest.TestCase):
    def test_subdl_signed_download_path_is_sanitized(self):
        rows=[{"language":"AR","url":"https://dl.subdl.com/subtitle/123.zip?api_key=private-token"},
              {"language":"EN","url":"/subtitle/456.zip?api_key=private-token&extra=1"},
              {"language":"EN","url":"https://evil.invalid/subtitle/789.zip?api_key=private-token"}]
        replies=iter([dl(rows=rows),dl(rows=[])])
        p=SubdlProvider(api_key="configured-key",transport=lambda *args:next(replies))
        found=p.search(MOVIE).candidates
        self.assertEqual(len(found),1)
        self.assertEqual(found[0].subtitle_id,"/subtitle/123.zip")
        self.assertTrue(found[0].authenticated_download)
        self.assertNotIn("private-token",repr(found))

    @patch("subtitle_providers.http.client.HTTPSConnection")
    def test_differentiate_dns_from_invalid_json(self,conn):
        import socket
        from subtitle_download import safe_failure_detail
        res=conn.return_value.getresponse.return_value
        res.status=200
        res.read.return_value=b"<html>not json</html>"
        with self.assertRaises(ProviderError) as err:
            request_json("www.podnapisi.net","/subtitles/search/advanced",{}, {})
        self.assertEqual(safe_failure_detail(err.exception),"invalid_json")
        conn.return_value.request.side_effect=socket.gaierror("private details")
        with self.assertRaises(ProviderError) as err:
            request_json("www.podnapisi.net","/subtitles/search/advanced",{}, {})
        self.assertEqual(safe_failure_detail(err.exception),"dns")

class SubSourceLanguageRecoveryTests(unittest.TestCase):
    def test_capped_unknown_pages_recover_arabic_without_false_completeness(self):
        calls=[]
        def transport(host,path,params,headers):
            calls.append(dict(params))
            if path.endswith("/movies/search"):
                return ss_movie()
            if "language" not in params:
                return {"data":[{"subtitleId":i+1,"movieId":9,"language":"English"} for i in range(100)]}
            if params["language"]=="arabic":
                return {"data":[{"subtitleId":101,"movieId":9,"language":"Arabic"},
                                {"subtitleId":102,"movieId":8,"language":"Arabic"},
                                {"subtitleId":103,"movieId":9,"language":"English"},
                                {"subtitleId":104,"movieId":9,"language":"Arabic","isForced":True}]}
            return {"data":[]}
        p=SubSourceProvider(api_key="synthetic",transport=transport)
        result=ProviderRegistry([p]).search(MOVIE)
        self.assertTrue(result.incomplete)
        self.assertEqual(result.candidates[0].candidate.subtitle_id,"101")
        self.assertEqual(result.candidates[0].language.code,"ar")
        self.assertEqual(len(result.candidates),101)
        self.assertEqual(len(calls),9)

    def test_language_recovery_stops_at_quota_and_preserves_results(self):
        calls=[]
        def transport(host,path,params,headers):
            calls.append(dict(params))
            if path.endswith("/movies/search"):
                return ss_movie()
            if "language" not in params:
                return {"data":[{"subtitleId":i+1,"movieId":9,"language":"English"} for i in range(100)]}
            if params["language"]=="arabic":
                return {"data":[{"subtitleId":101,"movieId":9,"language":"Arabic"}]}
            raise ProviderRateLimitError("quota")
        p=SubSourceProvider(api_key="synthetic",transport=transport)
        result=ProviderRegistry([p]).search(MOVIE)
        self.assertTrue(result.incomplete)
        self.assertEqual(result.candidates[0].language.code,"ar")
        self.assertEqual(len(calls),4)

class SubSourceShortPageRecoveryTests(unittest.TestCase):
    def run_search(self, initial, replies):
        calls=[]
        pending=iter(replies)
        def transport(host,path,params,headers):
            calls.append(dict(params))
            if path.endswith("/movies/search"):
                return ss_movie()
            if "language" not in params:
                return initial
            value=next(pending)
            if isinstance(value,Exception):
                raise value
            return value
        provider=SubSourceProvider(api_key="synthetic",transport=transport)
        return ProviderRegistry([provider]).search(MOVIE), calls

    def test_short_unknown_page_recovers_arabic_only(self):
        initial={"data":[{"subtitleId":i+1,"movieId":9,"language":"English"} for i in range(89)]}
        arabic={"data":[{"subtitleId":90,"movieId":9,"language":"Arabic"},
                        {"subtitleId":91,"movieId":8,"language":"Arabic"},
                        {"subtitleId":92,"movieId":9,"language":"French"},
                        {"subtitleId":93,"movieId":9,"language":"Arabic","ai_translated":True}]}
        result,calls=self.run_search(initial,[arabic])
        self.assertTrue(result.incomplete)
        self.assertEqual(len(result.candidates),90)
        self.assertEqual(result.candidates[0].candidate.subtitle_id,"90")
        self.assertEqual([c["language"] for c in calls if "language" in c],["arabic"])

    def test_short_arabic_and_complete_pages_skip_recovery(self):
        for initial in ({"data":ss_subs("Arabic")["data"]}, ss_subs("English")):
            result,calls=self.run_search(initial,[])
            self.assertEqual(len(calls),2)
            self.assertEqual(len(result.candidates),1)
            self.assertEqual(result.incomplete,"pagination" not in initial)

    def test_only_languages_above_best_candidate_are_probed(self):
        initial={"data":ss_subs("French")["data"]}
        result,calls=self.run_search(initial,[{"data":[]},{"data":[
            {"subtitleId":16,"movieId":9,"language":"English"}]}])
        self.assertTrue(result.incomplete)
        self.assertEqual(result.candidates[0].language.code,"en")
        self.assertEqual([c["language"] for c in calls if "language" in c],["arabic","english"])

    def test_short_page_quota_retains_existing_candidates(self):
        initial={"data":ss_subs("Japanese")["data"]}
        result,calls=self.run_search(initial,[ProviderRateLimitError("quota")])
        self.assertTrue(result.incomplete)
        self.assertEqual(result.candidates[0].language.code,"ja")
        self.assertEqual(len(calls),3)
