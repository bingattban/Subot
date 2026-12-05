"""Exercise actual OpenSubtitles HTTP request construction and credential boundaries."""
import json
from unittest import TestCase
from unittest.mock import patch
from providers import MovieIdentity, ProviderError, ProviderAuthError, ProviderRateLimitError
from subtitle_providers import OpenSubtitlesProvider, request_opensubtitles
from subtitle_download import request_bytes

MOVIE=MovieIdentity("Example",2010,42,"tt1234567")
DATA="1\n00:00:01,000 --> 00:00:02,000\nمرحبا\n".encode()
LINK="https://www.opensubtitles.com/download/"+"A"*64+"/subfile/Example%20Movie.srt"

class CanonicalOpenSubtitlesTests(TestCase):
    @patch("subtitle_providers.http.client.HTTPSConnection")
    def test_sorted_query_and_form_encoding(self,conn):
        res=conn.return_value.getresponse.return_value
        res.status=200
        res.read.return_value=b'{"data":[],"total_pages":1}'
        request_opensubtitles("api.opensubtitles.com","GET","/api/v1/subtitles",
                             {"query":"Example Movie","type":"movie","languages":"ar","page":1},
                             {"Api-Key":"synthetic"})
        conn.return_value.request.assert_called_once_with("GET",
            "/api/v1/subtitles?languages=ar&page=1&query=Example+Movie&type=movie",
            body=None,headers={"Api-Key":"synthetic"})
        conn.return_value.close.assert_called_once()

    @patch("subtitle_providers.http.client.HTTPSConnection")
    def test_real_search_login_and_download_requests(self,conn):
        from unittest.mock import Mock
        row={"attributes":{"language":"ar","feature_details":{"feature_type":"Movie",
             "imdb_id":1234567,"tmdb_id":42,"year":2010},"files":[{"file_id":17}]}}
        replies=[{"token":"synthetic.jwt","base_url":"vip-api.opensubtitles.com"},
                 {"data":[row],"total_pages":1},{"data":[row],"total_pages":1},{"link":LINK}]
        responses=[]
        for reply in replies:
            response=Mock(status=200)
            response.read.return_value=json.dumps(reply).encode()
            responses.append(response)
        conn.return_value.getresponse.side_effect=responses
        download=Mock(return_value=DATA)
        provider=OpenSubtitlesProvider("key","user","password",download_transport=download)
        batch=provider.search(MOVIE)
        self.assertEqual(len(batch.candidates),1)
        self.assertEqual(provider.download(batch.candidates[0]),DATA)
        calls=conn.return_value.request.call_args_list
        self.assertEqual(calls[0].args,("POST","/api/v1/login"))
        self.assertEqual(json.loads(calls[0].kwargs["body"]),{"username":"user","password":"password"})
        prefix="/api/v1/subtitles?ai_translated=exclude&imdb_id=1234567"
        self.assertEqual(calls[1].args,("GET",prefix+"&languages=ar&order_by=download_count&order_direction=desc&page=1&type=movie"))
        self.assertEqual(calls[2].args,("GET",prefix+"&order_by=download_count&order_direction=desc&page=1&type=movie"))
        self.assertEqual(calls[3].args,("POST","/api/v1/download"))
        self.assertEqual(json.loads(calls[3].kwargs["body"]),{"file_id":17})
        self.assertEqual(calls[1].kwargs["headers"]["Authorization"],"Bearer synthetic.jwt")
        self.assertTrue(all(c.args[0]=="vip-api.opensubtitles.com" for c in conn.call_args_list[1:]))
        download.assert_called_once_with(LINK,"www.opensubtitles.com","")

    @patch("subtitle_providers.http.client.HTTPSConnection")
    def test_redirect_never_follows_or_reads_location(self,conn):
        res=conn.return_value.getresponse.return_value
        for method,path in (("GET","/api/v1/subtitles"),("POST","/api/v1/login"),("POST","/api/v1/download")):
            for status in (301,302,307,308):
                with self.subTest(method=method,status=status):
                    conn.reset_mock()
                    res.status=status
                    res.getheader.return_value="https://evil.invalid/private-token"
                    with self.assertRaisesRegex(ProviderError,"unexpected redirect"):
                        request_opensubtitles("api.opensubtitles.com",method,path,{},{"Api-Key":"secret"})
                    conn.assert_called_once()
                    res.getheader.assert_not_called()
                    res.read.assert_not_called()

    @patch("subtitle_providers.http.client.HTTPSConnection")
    def test_auth_quota_and_other_errors_remain_distinct(self,conn):
        res=conn.return_value.getresponse.return_value
        for status,error in ((401,ProviderAuthError),(403,ProviderAuthError),(406,ProviderRateLimitError),
                             (429,ProviderRateLimitError),(500,ProviderError)):
            res.status=status
            with self.subTest(status=status),self.assertRaises(error):
                request_opensubtitles("api.opensubtitles.com","GET","/api/v1/subtitles",{}, {})
        res.read.assert_not_called()

    @patch("subtitle_download.http.client.HTTPSConnection")
    def test_signed_download_real_transport_no_account_headers(self,conn):
        res=conn.return_value.getresponse.return_value
        res.status=200
        res.getheader.return_value=None
        res.read.return_value=DATA
        self.assertEqual(request_bytes(LINK,"www.opensubtitles.com"),DATA)
        call=conn.return_value.request.call_args
        self.assertEqual(call.args,("GET","/download/"+"A"*64+"/subfile/Example%20Movie.srt"))
        self.assertNotIn("Api-Key",call.kwargs["headers"])
        self.assertNotIn("Authorization",call.kwargs["headers"])

class CanonicalRedirectRecoveryTests(TestCase):
    @patch("subtitle_providers.http.client.HTTPSConnection")
    def test_same_origin_canonical_get(self,conn):
        from unittest.mock import Mock
        redirect=Mock(status=301)
        redirect.getheader.return_value="/api/v1/subtitles?imdb_id=1234567&languages=ar&type=movie"
        ok=Mock(status=200)
        ok.read.return_value=b'{"data":[],"total_pages":1}'
        conn.return_value.getresponse.side_effect=[redirect,ok]
        headers={"Api-Key":"synthetic","Authorization":"Bearer synthetic"}
        request_opensubtitles("api.opensubtitles.com","GET","/api/v1/subtitles",
                             {"imdb_id":1234567,"languages":"ar","type":"movie","page":1},headers)
        self.assertEqual(conn.call_count,2)
        self.assertEqual(conn.return_value.request.call_args.args[1],redirect.getheader.return_value)
        self.assertEqual(conn.return_value.request.call_args.kwargs["headers"],headers)

    @patch("subtitle_providers.http.client.HTTPSConnection")
    def test_reject_changed_scope_and_foreign_origin(self,conn):
        res=conn.return_value.getresponse.return_value
        res.status=301
        for location in ("https://evil.invalid/api/v1/subtitles?imdb_id=1234567&languages=ar",
                         "/api/v1/subtitles?imdb_id=7654321&languages=ar",
                         "/api/v1/subtitles?imdb_id=1234567",
                         "/api/v1/subtitles?imdb_id=1234567&languages=ar&api_key=secret"):
            conn.reset_mock()
            res.getheader.return_value=location
            with self.assertRaises(ProviderError):
                request_opensubtitles("api.opensubtitles.com","GET","/api/v1/subtitles",
                                     {"imdb_id":1234567,"languages":"ar","page":1},{})
            conn.assert_called_once()
