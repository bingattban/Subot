import io
import unittest
import zipfile
from unittest.mock import patch
from providers import MovieIdentity, SubtitleCandidate, ProviderError, ProviderRegistry
from subtitle_providers import SubdlProvider, SubSourceProvider, WyzieProvider
from subtitle_download import validate_srt, validate_payload, request_bytes, download_best, MAX_SRT, MAX_DOWNLOAD

MOVIE=MovieIdentity("Example",2010,42,"tt1234567")
SRT="1\n00:00:01,000 --> 00:00:02,000\nHello\n\n2\n00:00:02,500 --> 00:00:04,000\nWorld\n"
DATA=SRT.encode()

def archive(entries):
    out=io.BytesIO()
    with zipfile.ZipFile(out,"w",compression=zipfile.ZIP_DEFLATED) as z:
        for name,data in entries:
            z.writestr(name,data)
    return out.getvalue()

class DownloadTests(unittest.TestCase):
    def test_utf8_unchanged(self):
        self.assertEqual(validate_srt(DATA,"en"),DATA)

    def test_arabic_legacy_and_utf16(self):
        text=SRT.replace("Hello","مرحبا").replace("World","العالم")
        for encoding in ("cp1256","utf-16","utf-8-sig"):
            self.assertEqual(validate_srt(text.encode(encoding),"ar"),text.encode())

    def test_invalid_srt(self):
        for data in (b"<html>error</html>",b'{"error":1}',b"abc",DATA.replace(b"World",b"<script>bad</script>"),
                     DATA.replace(b"00:00:04",b"00:00:01"),DATA.replace(b"Hello",b"\x00"),DATA+b"\n3\nbad\ntext"):
            with self.subTest(data=data), self.assertRaises(ProviderError):
                validate_srt(data,"en")

    def test_local_inversion_repaired_without_text_or_timing_changes(self):
        first = "2\n00:00:04.000 --> 00:00:05.000 X1:1 X2:2 Y1:3 Y2:4\n<i>العالم</i>\nسطر ثان"
        second = "1\n00:00:01,000 --> 00:00:03,000\nمرحبا"
        original = (first+"\n\n"+second+"\n").encode()
        expected = (second+"\n\n"+first+"\n").encode()
        self.assertEqual(validate_srt(original,"ar"),expected)
        self.assertEqual(validate_srt(expected,"ar"),expected)
        self.assertEqual(validate_payload(archive([("movie.srt",original)]),"ar"),expected)

    def test_renumber_sequential_input_only_when_reordered(self):
        original = b"1\n00:00:04,000 --> 00:00:05,000\nB\n\n2\n00:00:01,000 --> 00:00:02,000\nA\n"
        expected = b"1\n00:00:01,000 --> 00:00:02,000\nA\n\n2\n00:00:04,000 --> 00:00:05,000\nB\n"
        self.assertEqual(validate_srt(original,"en"),expected)
        self.assertEqual(validate_srt(expected.replace(b"1\n",b"9\n",1),"en"),expected.replace(b"1\n",b"9\n",1))

    def test_reject_ambiguous_inversions_and_distant_sections(self):
        def blocks(intervals):
            return ("\n\n".join(f"{i}\n00:00:{a:02d},000 --> 00:00:{b:02d},000\ncue {i}"
                                for i,(a,b) in enumerate(intervals,1))+"\n").encode()
        for intervals in ([(4,8),(2,6)],[(5,6),(3,4),(1,2)],
                          [(40,41),(1,2)],[(1,4),(6,7),(3,5)],
                          [(4,5),(1,2),(3,6)],[(4,4),(1,2)]):
            with self.subTest(intervals=intervals), self.assertRaisesRegex(ProviderError,"cue order or duration"):
                validate_srt(blocks(intervals),"en")

    def test_already_ordered_overlaps_remain_unchanged(self):
        data = b"1\n00:00:01,000 --> 00:00:05,000\nSpeaker A\n\n2\n00:00:02,000 --> 00:00:04,000\nSpeaker B\n"
        self.assertEqual(validate_srt(data,"en"),data)

    def test_repair_budget_and_privacy(self):
        from subtitle_download import MAX_REPAIR_PAIRS
        def time(seconds):
            return f"00:{seconds//60:02d}:{seconds%60:02d},000"
        def data(n):
            return ("\n\n".join(f"{i}\n{time(a)} --> {time(a+1)}\nPRIVATE_TEXT"
                                for i,a in enumerate((a for p in range(n) for a in (p*6+3,p*6)),1))+"\n").encode()
        with self.assertLogs("subtitle_download",level="INFO") as logs:
            repaired=validate_srt(data(MAX_REPAIR_PAIRS),"en")
        self.assertEqual(repaired.count(b"PRIVATE_TEXT"),MAX_REPAIR_PAIRS*2)
        self.assertNotIn("PRIVATE_TEXT","\n".join(logs.output))
        with self.assertRaises(ProviderError):
            validate_srt(data(MAX_REPAIR_PAIRS+1),"en")

    def test_srt_size(self):
        with self.assertRaises(ProviderError):
            validate_srt(b"x"*(MAX_SRT+1),"en")

    def test_zip_and_duplicates(self):
        self.assertEqual(validate_payload(archive([("folder/movie.srt",DATA),("readme.txt",b"x")]),"en"),DATA)
        self.assertEqual(validate_payload(archive([("a.srt",DATA),("b.srt",DATA)]),"en"),DATA)

    def test_ambiguous_zip(self):
        with self.assertRaises(ProviderError):
            validate_payload(archive([("a.srt",DATA),("b.srt",DATA.replace(b"Hello",b"Other"))]),"en")

    def test_traversal_and_no_srt_and_bomb(self):
        for data in (archive([("../a.srt",DATA)]),archive([("C:/a.srt",DATA)]),
                     archive([("readme.txt",DATA)]),archive([("a.srt",b"x"*MAX_SRT)]),b"PKbroken"):
            with self.assertRaises(ProviderError):
                validate_payload(data,"en")

    def test_subdl_download_no_key(self):
        calls=[]
        p=SubdlProvider(api_key="secret",download_transport=lambda *a: calls.append(a) or archive([("a.srt",DATA)]))
        self.assertEqual(p.download(SubtitleCandidate(MOVIE,"en","/subtitle/123.zip")),DATA)
        self.assertEqual(calls,[("https://dl.subdl.com/subtitle/123.zip","dl.subdl.com","")])

    def test_subsource_download_key_only_correct_host(self):
        calls=[]
        p=SubSourceProvider(api_key="secret",download_transport=lambda *a:calls.append(a) or DATA)
        self.assertEqual(p.download(SubtitleCandidate(MOVIE,"en","123")),DATA)
        self.assertEqual(calls,[("https://api.subsource.net/api/v1/subtitles/123/download","api.subsource.net","secret")])

    def test_wyzie_revalidates_signed_url(self):
        calls=[]
        row={"id":"123","source":"charlie","language":"en","media":"Example","format":"srt","ai":False,
             "url":"https://sub.wyzie.io/c/abc/id/123?tok=synthetic"}
        p=WyzieProvider(api_key="secret",transport=lambda *a:[row],download_transport=lambda *a:calls.append(a) or DATA)
        c=p.search(MOVIE).candidates[0]
        self.assertEqual(p.download(c),DATA)
        self.assertEqual(calls[0][0],row["url"])
        self.assertNotIn("synthetic",repr(c))
        row["url"]="https://evil.invalid/c/abc/id/123?tok=synthetic"
        with self.assertRaises(ProviderError):
            p.download(c)
        self.assertEqual(len(calls),1)

    def test_wyzie_movie_id_in_documented_download_url(self):
        calls=[]
        row={"id":"123","source":"charlie","language":"en","media":"Example","format":"srt","ai":False,
             "url":"https://sub.wyzie.io/c/abc/id/123?format=srt&encoding=UTF-8&id=tt1234567&tok=synthetic"}
        p=WyzieProvider(api_key="secret",transport=lambda *a:[row],download_transport=lambda *a:calls.append(a) or DATA)
        c=p.search(MOVIE).candidates[0]
        self.assertEqual(p.download(c),DATA)
        row["url"]=row["url"].replace("tt1234567","tt9999999")
        with self.assertRaises(ProviderError):
            p.download(c)
        self.assertEqual(len(calls),1)

    @patch("subtitle_download.http.client.HTTPSConnection")
    def test_unapproved_urls_never_connect(self,conn):
        for url in ("http://dl.subdl.com/subtitle/a.zip","https://evil.invalid/subtitle/a.zip",
                    "https://dl.subdl.com@evil.invalid/subtitle/a.zip","https://dl.subdl.com/subtitle/a.zip?key=x"):
            with self.assertRaises(ProviderError):
                request_bytes(url,"dl.subdl.com")
        conn.assert_not_called()

    @patch("subtitle_download.http.client.HTTPSConnection")
    def test_redirect_and_compressed_body_rejected(self,conn):
        res=conn.return_value.getresponse.return_value
        res.status=302
        with self.assertRaises(ProviderError):
            request_bytes("https://dl.subdl.com/subtitle/a.zip","dl.subdl.com")
        res.status=200
        res.getheader.side_effect=lambda name: "gzip" if name=="Content-Encoding" else None
        with self.assertRaises(ProviderError):
            request_bytes("https://dl.subdl.com/subtitle/a.zip","dl.subdl.com")

    @patch("subtitle_download.http.client.HTTPSConnection")
    def test_bounded_response(self,conn):
        res=conn.return_value.getresponse.return_value
        res.status=200
        res.getheader.return_value=None
        res.read.return_value=b"x"*(MAX_DOWNLOAD+1)
        with self.assertRaises(ProviderError):
            request_bytes("https://dl.subdl.com/subtitle/a.zip","dl.subdl.com")
        res.read.assert_called_once_with(MAX_DOWNLOAD+1)

    def test_fallback_to_original_english_when_arabic_invalid(self):
        def response(*a):
            return {"status":True,"results":[{"tmdb_id":42,"year":2010}],"subtitles":[
                {"lang":"AR","url":"/subtitle/ar.zip"},{"lang":"EN","url":"/subtitle/en.zip"}]}
        p=SubdlProvider(api_key="x",transport=response,download_transport=lambda url,*a: b"<html>error</html>" if "ar.zip" in url else DATA)
        outcome=download_best(ProviderRegistry([p]).search(MOVIE))
        self.assertEqual(outcome.selected.language.code,"en")
        self.assertEqual(outcome.data,DATA)
        self.assertEqual(outcome.failed,1)
        self.assertTrue(outcome.incomplete)

    def test_download_rotates_sources_within_language_priority(self):
        from unittest.mock import Mock
        a,b=Mock(),Mock()
        a.key,b.key="first","second"
        a.configured.return_value=b.configured.return_value=True
        a.search.return_value=[SubtitleCandidate(MOVIE,"ar",str(i),downloads=100-i) for i in range(20)]
        b.search.return_value=[SubtitleCandidate(MOVIE,"ar","good"),SubtitleCandidate(MOVIE,"en","english")]
        a.download.side_effect=ProviderError("failed")
        b.download.return_value=DATA
        result=download_best(ProviderRegistry([a,b]).search(MOVIE),max_attempts=2)
        self.assertEqual(result.selected.provider.key,"second")
        self.assertEqual(result.selected.language.code,"ar")
        a.download.assert_called_once()
        b.download.assert_called_once()

    def test_download_never_promotes_english_over_arabic(self):
        from unittest.mock import Mock
        a,b=Mock(),Mock()
        a.key,b.key="first","second"
        a.configured.return_value=b.configured.return_value=True
        a.search.return_value=[SubtitleCandidate(MOVIE,"ar","bad",downloads=100),SubtitleCandidate(MOVIE,"ar","good")]
        b.search.return_value=[SubtitleCandidate(MOVIE,"en","english")]
        a.download.side_effect=[ProviderError("failed"),DATA]
        b.download.return_value=DATA
        result=download_best(ProviderRegistry([a,b]).search(MOVIE))
        self.assertEqual(result.selected.language.code,"ar")
        b.download.assert_not_called()

    @patch("subtitle_download.http.client.HTTPSConnection")
    def test_wyzie_documented_lang_signed_link_real_transport(self,conn):
        row={"id":"123","source":"charlie","language":"en","media":"Example","format":"srt","ai":False,
             "url":"https://sub.wyzie.io/c/abc/id/123?format=srt&encoding=UTF-8&tok=synthetic%2Btoken&lang=en"}
        res=conn.return_value.getresponse.return_value
        res.status=200
        res.getheader.return_value=None
        res.read.return_value=DATA
        p=WyzieProvider(api_key="secret",transport=lambda *a:[row])
        candidate=p.search(MOVIE).candidates[0]
        row["downloadCount"]=20
        self.assertEqual(p.download(candidate),DATA)
        request=conn.return_value.request.call_args.args[1]
        self.assertEqual(request,"/c/abc/id/123?format=srt&encoding=UTF-8&tok=synthetic%2Btoken&lang=en")
        row["url"]=row["url"].replace("lang=en","lang=ar")
        with self.assertRaises(ProviderError):
            p.download(candidate)
        conn.return_value.request.assert_called_once()

    @patch("subtitle_download.http.client.HTTPSConnection")
    def test_subsource_search_to_real_transport_download(self,conn):
        res=conn.return_value.getresponse.return_value
        res.status=200
        res.getheader.return_value=None
        res.read.return_value=archive([("movie.srt",DATA)])
        def metadata(host,path,params,headers):
            if path.endswith("movies/search"):
                return {"data":[{"movieId":9,"imdbId":"tt1234567","releaseYear":2010}]}
            return {"data":[{"subtitleId":15,"movieId":9,"language":"English"}],"pagination":{"totalPages":1}}
        p=SubSourceProvider(api_key="secret",transport=metadata)
        result=download_best(ProviderRegistry([p]).search(MOVIE))
        self.assertEqual(result.data,DATA)
        conn.return_value.request.assert_called_once()
        self.assertEqual(conn.return_value.request.call_args.args[1],"/api/v1/subtitles/15/download")
        self.assertEqual(conn.return_value.request.call_args.kwargs["headers"]["X-API-Key"],"secret")

    def test_safe_detail_only_known_messages(self):
        from subtitle_download import safe_failure_detail
        self.assertEqual(safe_failure_detail(ProviderError("Unapproved subtitle download target")),"rejected_link")
        self.assertEqual(safe_failure_detail(ProviderError("secret=private")),"unspecified")

class SignedTransportTests(unittest.TestCase):
    @patch("subtitle_download.http.client.HTTPSConnection")
    def test_subdl_signed_download_uses_configured_key_only(self,conn):
        res=conn.return_value.getresponse.return_value
        res.status=200
        res.getheader.return_value=None
        res.read.return_value=DATA
        p=SubdlProvider(api_key="configured-key")
        candidate=SubtitleCandidate(MOVIE,"en","/subtitle/123.zip",authenticated_download=True)
        self.assertEqual(p.download(candidate),DATA)
        call=conn.return_value.request.call_args
        self.assertEqual(call.args,("GET","/subtitle/123.zip?api_key=configured-key"))
        self.assertNotIn("X-API-Key",call.kwargs["headers"])

    @patch("subtitle_download.http.client.HTTPSConnection")
    def test_subsource_real_transport_fixed_download_path(self,conn):
        res=conn.return_value.getresponse.return_value
        res.status=200
        res.getheader.return_value=None
        res.read.return_value=DATA
        p=SubSourceProvider(api_key="configured-key")
        self.assertEqual(p.download(SubtitleCandidate(MOVIE,"en","abc_123-456")),DATA)
        call=conn.return_value.request.call_args
        self.assertEqual(call.args,("GET","/api/v1/subtitles/abc_123-456/download"))
        self.assertEqual(call.kwargs["headers"]["X-API-Key"],"configured-key")

class SubdlQueryAuthenticationTests(unittest.TestCase):
    @patch("subtitle_download.http.client.HTTPSConnection")
    def test_query_encoded_and_never_redirected(self,conn):
        res=conn.return_value.getresponse.return_value
        res.status=302
        p=SubdlProvider(api_key="test+key&x=1")
        candidate=SubtitleCandidate(MOVIE,"en","/subtitle/123.zip",authenticated_download=True)
        with self.assertRaises(ProviderError):
            p.download(candidate)
        self.assertEqual(conn.return_value.request.call_args.args[1],
                         "/subtitle/123.zip?api_key=test%2Bkey%26x%3D1")
        conn.assert_called_once()
        res.getheader.assert_not_called()
        conn.reset_mock()
        with self.assertRaises(ProviderError):
            request_bytes("https://evil.invalid/subtitle/123.zip","dl.subdl.com","test")
        conn.assert_not_called()

class DownloadBudgetRecoveryTests(unittest.TestCase):
    def make_provider(self, key, languages):
        from unittest.mock import Mock
        provider=Mock()
        provider.key=key
        provider.configured.return_value=True
        provider.search.return_value=[SubtitleCandidate(MOVIE,lang,key+str(i),downloads=100-i)
                                      for i,lang in enumerate(languages)]
        return provider

    def test_unused_budget_recovers_deferred_arabic(self):
        a=self.make_provider("first",["ar"]*4)
        b=self.make_provider("second",["ar"])
        a.download.side_effect=[ProviderError("failed")]*3+[DATA]
        b.download.side_effect=ProviderError("failed")
        result=download_best(ProviderRegistry([a,b]).search(MOVIE),max_attempts=6)
        self.assertEqual(result.selected.candidate.subtitle_id,"first3")
        self.assertEqual(result.selected.language.code,"ar")
        self.assertEqual(result.failed,4)
        self.assertTrue(result.incomplete)
        self.assertEqual(a.download.call_count,4)
        b.download.assert_called_once()
        self.assertEqual(len({call.args[0].subtitle_id for call in a.download.call_args_list}),4)

    def test_global_limit_still_applies_to_recovery(self):
        a=self.make_provider("first",["ar"]*10)
        b=self.make_provider("second",["ar"])
        a.download.side_effect=b.download.side_effect=ProviderError("failed")
        with self.assertRaises(ProviderError):
            download_best(ProviderRegistry([a,b]).search(MOVIE),max_attempts=6)
        self.assertEqual(a.download.call_count+b.download.call_count,6)
        self.assertEqual(len({call.args[0].subtitle_id for call in a.download.call_args_list}),5)

    def test_quota_and_auth_do_not_retry_unavailable_provider(self):
        from providers import ProviderRateLimitError, ProviderAuthError
        for error in (ProviderRateLimitError("quota"), ProviderAuthError("auth")):
            a=self.make_provider("first",["ar"]*10)
            b=self.make_provider("second",["en"])
            a.download.side_effect=error
            b.download.return_value=DATA
            result=download_best(ProviderRegistry([a,b]).search(MOVIE),max_attempts=6)
            self.assertEqual(result.selected.language.code,"en")
            self.assertTrue(result.incomplete)
            a.download.assert_called_once()

    def test_internal_failure_isolated_and_not_logged_raw(self):
        a=self.make_provider("first",["ar"]*4)
        b=self.make_provider("second",["ar"])
        a.download.side_effect=RuntimeError("private-synthetic-message")
        b.download.return_value=DATA
        with self.assertLogs("subtitle_download",level="WARNING") as logs:
            result=download_best(ProviderRegistry([a,b]).search(MOVIE),max_attempts=6)
        self.assertEqual(result.selected.provider.key,"second")
        self.assertTrue(result.incomplete)
        self.assertEqual(result.failed,1)
        a.download.assert_called_once()
        self.assertIn("internal_error","\n".join(logs.output))
        self.assertNotIn("private-synthetic-message","\n".join(logs.output))

    def test_arabic_beyond_old_provider_share_precedes_english(self):
        a=self.make_provider("first",["ar"]*4)
        b=self.make_provider("second",["en"])
        a.download.side_effect=[ProviderError("failed")]*3+[DATA]
        b.download.return_value=DATA
        result=download_best(ProviderRegistry([a,b]).search(MOVIE),max_attempts=6)
        self.assertEqual(result.selected.language.code,"ar")
        self.assertEqual(a.download.call_count,4)
        b.download.assert_not_called()
        self.assertTrue(result.incomplete)

    def test_fallback_after_all_higher_priority_candidates_fail(self):
        a=self.make_provider("first",["ar"]*4)
        b=self.make_provider("second",["en"])
        a.download.side_effect=ProviderError("failed")
        b.download.return_value=DATA
        result=download_best(ProviderRegistry([a,b]).search(MOVIE),max_attempts=6)
        self.assertEqual(result.selected.language.code,"en")
        self.assertEqual(a.download.call_count,4)
        b.download.assert_called_once()
        self.assertTrue(result.incomplete)

    def test_budget_reserves_english_after_arabic_failures(self):
        a=self.make_provider("first",["ar"]*10)
        b=self.make_provider("second",["en"])
        a.download.side_effect=ProviderError("failed")
        b.download.return_value=DATA
        result=download_best(ProviderRegistry([a,b]).search(MOVIE),max_attempts=6)
        self.assertEqual(a.download.call_count,5)
        b.download.assert_called_once()
        self.assertEqual(result.selected.language.code,"en")
        self.assertEqual(result.failed,5)
        self.assertTrue(result.incomplete)

    def test_budget_reserves_multiple_language_groups(self):
        a=self.make_provider("first",["ar"]*10+["en"]*10+["fr"])
        def download(candidate):
            if candidate.language=="fr":
                return DATA
            raise ProviderError("failed")
        a.download.side_effect=download
        result=download_best(ProviderRegistry([a]).search(MOVIE),max_attempts=5)
        self.assertEqual([c.args[0].language for c in a.download.call_args_list],
                         ["ar","ar","ar","en","fr"])
        self.assertEqual(result.selected.language.code,"fr")
        self.assertTrue(result.incomplete)

    def test_one_attempt_always_prefers_arabic(self):
        a=self.make_provider("first",["ar"])
        b=self.make_provider("second",["en"])
        a.download.side_effect=ProviderError("failed")
        b.download.return_value=DATA
        with self.assertRaises(ProviderError):
            download_best(ProviderRegistry([a,b]).search(MOVIE),max_attempts=1)
        a.download.assert_called_once()
        b.download.assert_not_called()

    def test_quarantine_reclaims_unreachable_lower_language_reserve(self):
        from providers import ProviderRateLimitError
        a=self.make_provider("first",["ar"]*5)
        b=self.make_provider("second",["ar","en","fr"])
        a.download.side_effect=[ProviderError("failed")]*3+[DATA]
        b.download.side_effect=ProviderRateLimitError("quota")
        result=download_best(ProviderRegistry([a,b]).search(MOVIE),max_attempts=5)
        self.assertEqual(result.selected.language.code,"ar")
        self.assertEqual(a.download.call_count,4)
        b.download.assert_called_once()

    def test_all_priority_groups_preserved_even_if_input_unsorted(self):
        from dataclasses import replace
        a=self.make_provider("first",["ja","fr","en","ar"])
        a.download.side_effect=[ProviderError("failed")]*3+[DATA]
        outcome=ProviderRegistry([a]).search(MOVIE)
        result=download_best(replace(outcome,candidates=tuple(reversed(outcome.candidates))),max_attempts=6)
        self.assertEqual([c.args[0].language for c in a.download.call_args_list],["ar","en","fr","ja"])
        self.assertEqual(result.selected.language.code,"ja")

    def test_small_budget_gives_each_arabic_provider_first_chance(self):
        a=self.make_provider("first",["ar"]*10)
        b=self.make_provider("second",["ar","en"])
        a.download.side_effect=ProviderError("failed")
        b.download.return_value=DATA
        result=download_best(ProviderRegistry([a,b]).search(MOVIE),max_attempts=2)
        self.assertEqual(result.selected.language.code,"ar")
        a.download.assert_called_once()
        b.download.assert_called_once()
        self.assertEqual(b.download.call_args.args[0].language,"ar")

    def test_first_round_then_reserve_lower_language(self):
        from unittest.mock import Mock
        a=self.make_provider("first",["ar"]*10)
        b=self.make_provider("second",["ar"]*10)
        c=self.make_provider("third",["en"])
        trace=Mock()
        trace.attach_mock(a.download,"a")
        trace.attach_mock(b.download,"b")
        trace.attach_mock(c.download,"c")
        a.download.side_effect=b.download.side_effect=ProviderError("failed")
        c.download.return_value=DATA
        result=download_best(ProviderRegistry([a,b,c]).search(MOVIE),max_attempts=3)
        self.assertEqual([call[0] for call in trace.mock_calls],["a","b","c"])
        self.assertEqual(result.selected.language.code,"en")
        self.assertEqual(result.failed,2)
        self.assertTrue(result.incomplete)

    def test_budget_never_exceeds_limit_when_sources_outnumber_attempts(self):
        a=self.make_provider("first",["ar","en"])
        b=self.make_provider("second",["ar"])
        c=self.make_provider("third",["ar"])
        for provider in (a,b,c):
            provider.download.side_effect=ProviderError("failed")
        with self.assertRaises(ProviderError):
            download_best(ProviderRegistry([a,b,c]).search(MOVIE),max_attempts=2)
        a.download.assert_called_once()
        b.download.assert_called_once()
        c.download.assert_not_called()
        self.assertEqual(a.download.call_args.args[0].language,"ar")

    def test_unavailable_source_does_not_prevent_first_round_in_current_group(self):
        from providers import ProviderRateLimitError
        a=self.make_provider("first",["ar"]*4)
        b=self.make_provider("second",["ar","en"])
        c=self.make_provider("third",["ar","fr"])
        a.download.side_effect=ProviderRateLimitError("quota")
        b.download.side_effect=ProviderError("failed")
        c.download.return_value=DATA
        result=download_best(ProviderRegistry([a,b,c]).search(MOVIE),max_attempts=3)
        self.assertEqual(result.selected.language.code,"ar")
        self.assertEqual(result.selected.provider.key,"third")
        for provider in (a,b,c):
            provider.download.assert_called_once()

class DownloadTargetDiagnosticTests(unittest.TestCase):
    @patch("subtitle_download.http.client.HTTPSConnection")
    def test_rejected_targets_are_classified_without_raw_values_or_network(self,conn):
        samples=(
            ("https://evil.invalid/private-secret","dl.subdl.com","origin"),
            ("https://dl.subdl.com/private-secret","dl.subdl.com","path"),
            ("https://dl.subdl.com/subtitle/a.zip?key=private-secret","dl.subdl.com","query"),
            ("https://dl.subdl.com/subtitle/a.zip#private-secret","dl.subdl.com","fragment"),
            ("https://www.opensubtitles.com/download/"+"a"*32+"/subfile/private-secret%2Ffile.srt",
             "www.opensubtitles.com","filename"),
            ("https://dl.subdl.com/subtitle/private secret.zip","dl.subdl.com","syntax"),
        )
        for url,host,reason in samples:
            with self.subTest(reason=reason):
                with self.assertLogs("subtitle_download",level="WARNING") as logs:
                    with self.assertRaises(ProviderError):
                        request_bytes(url,host)
                text="\n".join(logs.output)
                self.assertIn("reason="+reason,text)
                self.assertNotIn("private",text)
                self.assertNotIn("evil.invalid",text)
        conn.assert_not_called()


class DownloadNetworkCompatibilityTests(unittest.TestCase):
    @patch("subtitle_download.http.client.HTTPSConnection")
    def test_dns_timeout_and_other_transport_are_distinct(self, conn):
        import socket
        from subtitle_download import safe_failure_detail
        from runtime_safety import RuntimeEvents
        transport=conn.return_value
        for error, expected in (
            (socket.gaierror(-2,"private-dns-detail"),"dns"),
            (TimeoutError("private-timeout-detail"),"timeout"),
            (ConnectionResetError("private-transport-detail"),"transport")):
            with self.subTest(code=expected):
                transport.reset_mock()
                transport.request.side_effect=error
                with self.assertRaises(ProviderError) as caught:
                    request_bytes("https://dl.subdl.com/subtitle/a.zip","dl.subdl.com")
                self.assertEqual(safe_failure_detail(caught.exception),expected)
                self.assertNotIn("private",str(caught.exception))
                transport.close.assert_called_once()
                events=RuntimeEvents()
                events.record("subdl","download","provider_error",detail=safe_failure_detail(caught.exception))
                self.assertIn(" | "+expected,events.report())
                self.assertNotIn("private",events.report())


class EmptyQueryPython310RegressionTests(unittest.TestCase):
    @staticmethod
    def strict_310(query, **kwargs):
        from urllib.parse import parse_qsl
        if not query and kwargs.get("strict_parsing"):
            raise ValueError("bad query field")
        return parse_qsl(query, **kwargs)

    def test_unsigned_provider_targets_do_not_parse_empty_query(self):
        from subtitle_download import _target
        cases = (
            ("dl.subdl.com","/subtitle/a.zip"),
            ("api.subsource.net","/api/v1/subtitles/123/download"),
            ("www.opensubtitles.com","/download/"+"a"*64+"/subfile/Example%20Movie.srt"),
            ("sub.wyzie.io","/c/abc/id/123"),
        )
        with patch("subtitle_download.parse_qsl",side_effect=self.strict_310) as parser:
            for host,path in cases:
                with self.subTest(host=host):
                    self.assertEqual(_target("https://"+host+path,host),(path,{}))
                    self.assertEqual(_target("https://"+host+path+"?",host),(path,{}))
            parser.assert_not_called()

    def test_subdl_unsigned_candidates_survive_310_parser(self):
        from subtitle_providers import _subdl_link
        with patch("subtitle_providers.parse_qsl",side_effect=self.strict_310) as parser:
            for url in ("/subtitle/a.zip","subtitle/a.zip","https://dl.subdl.com/subtitle/a.zip"):
                self.assertEqual(_subdl_link(url),("/subtitle/a.zip",False))
            parser.assert_not_called()
            self.assertEqual(_subdl_link("/subtitle/a.zip?api_key=synthetic"),("/subtitle/a.zip",True))
            parser.assert_called_once()

    def test_nonempty_queries_remain_strict_and_bounded(self):
        from subtitle_download import _target
        from subtitle_providers import _subdl_link
        with patch("subtitle_download.parse_qsl",side_effect=self.strict_310), \
             patch("subtitle_providers.parse_qsl",side_effect=self.strict_310):
            for suffix in ("?broken","?api_key=","?api_key=a&api_key=b","?api_key=a&",
                           "?unexpected=value"):
                self.assertEqual(_subdl_link("/subtitle/a.zip"+suffix),(None,False))
                with self.assertRaises(ProviderError):
                    _target("https://dl.subdl.com/subtitle/a.zip"+suffix,"dl.subdl.com")
            self.assertEqual(_target("https://sub.wyzie.io/c/abc/id/123?tok=synthetic","sub.wyzie.io"),
                             ("/c/abc/id/123",{"tok":"synthetic"}))
            with self.assertRaises(ProviderError):
                _target("https://sub.wyzie.io/c/abc/id/123?tok=a&tok=b","sub.wyzie.io")
            with self.assertRaises(ProviderError):
                _target("https://www.podnapisi.net/subtitles/123/download","www.podnapisi.net")
