"""Provider compatibility without weakening certificate or identity checks."""
import ssl
from unittest import TestCase
from unittest.mock import Mock, patch
from providers import MovieIdentity, ProviderError, ProviderRateLimitError
from subtitle_providers import SubdlProvider, PodnapisiProvider, request_json
from subtitle_download import podnapisi_tls_context, request_bytes

MOVIE=MovieIdentity("Example",2010,42,"tt1234567")
POD_URL="https://www.podnapisi.net/subtitles/p1/download?container=zip"

def subdl(rows, **identity):
    return {"status":True,"results":[dict({"tmdb_id":42,"imdb_id":"tt1234567","year":2010,"type":"movie"},**identity)],"subtitles":rows}

def pod(**movie):
    return {"id":"p1","language":"ar","movie":dict({"title":"Example","year":2010,"type":"movie"},**movie),
            "flags":[],"releases":[],"custom_releases":["Example WEB-DL"]}

def weak_dh():
    error=ssl.SSLError("synthetic")
    error.reason="DH_KEY_TOO_SMALL"
    return error

class Phase32Tests(TestCase):
    def test_subdl_verified_imdb_fallback(self):
        empty=subdl([])
        transport=Mock(side_effect=[empty,empty,subdl([{"language":"AR","url":"/subtitle/123.zip"}]),empty])
        p=SubdlProvider("key",transport)
        self.assertEqual([x.subtitle_id for x in p.search(MOVIE).candidates],["/subtitle/123.zip"])
        calls=transport.call_args_list
        self.assertTrue(all(c.args[2].get("tmdb_id")==42 for c in calls[:2]))
        self.assertTrue(all(c.args[2].get("imdb_id")==MOVIE.imdb_id and "tmdb_id" not in c.args[2] for c in calls[2:]))

    def test_subdl_fallback_rejects_conflicting_id_and_ai(self):
        empty=subdl([])
        row={"language":"AR","url":"/subtitle/123.zip"}
        transport=Mock(side_effect=[empty,empty,subdl([row],imdb_id="tt7654321"),subdl([dict(row,production_type=3)])])
        batch=SubdlProvider("key",transport).search(MOVIE)
        self.assertEqual(batch.candidates,())
        self.assertTrue(batch.incomplete)

    def test_subdl_no_alternate_on_quota(self):
        transport=Mock(side_effect=[subdl([]),ProviderRateLimitError("quota")])
        with self.assertRaises(ProviderRateLimitError):
            SubdlProvider("key",transport).search(MOVIE)
        self.assertEqual(transport.call_count,2)

    def test_podnapisi_page_and_zero_episode_info(self):
        row=pod(episode_info={"season":0,"episode":None})
        p=PodnapisiProvider(True,Mock(return_value={"data":[row],"page":1,"all_pages":1}))
        batch=p.search(MOVIE)
        self.assertEqual(len(batch.candidates),1)
        self.assertEqual(batch.candidates[0].release,"Example WEB-DL")
        self.assertFalse(batch.incomplete)

    def test_podnapisi_mismatched_page_not_used(self):
        p=PodnapisiProvider(True,Mock(return_value={"data":[pod()],"page":2,"all_pages":2}))
        batch=p.search(MOVIE)
        self.assertEqual(batch.candidates,())
        self.assertTrue(batch.incomplete)

    def test_podnapisi_positive_episode_rejected(self):
        p=PodnapisiProvider(True,Mock(return_value={"data":[pod(episode_info={"season":1,"episode":1})],"all_pages":1}))
        self.assertEqual(p.search(MOVIE).candidates,())

    def test_tls_context_keeps_verification_and_security_level(self):
        context=podnapisi_tls_context()
        self.assertEqual(context.verify_mode,ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)
        self.assertGreaterEqual(context.minimum_version,ssl.TLSVersion.TLSv1_2)
        self.assertGreaterEqual(context.security_level,ssl.create_default_context().security_level)
        self.assertFalse(any(c["kea"]=="kx-dhe" for c in context.get_ciphers()))

    @patch("subtitle_providers.http.client.HTTPSConnection")
    def test_search_retry_only_weak_dh(self,conn):
        first,second=Mock(),Mock()
        first.request.side_effect=weak_dh()
        second.getresponse.return_value.status=200
        second.getresponse.return_value.read.return_value=b'{"data":[],"all_pages":1}'
        conn.side_effect=[first,second]
        self.assertEqual(request_json("www.podnapisi.net","/subtitles/search/advanced",{}, {})["data"],[])
        self.assertEqual(conn.call_count,2)
        self.assertTrue(conn.call_args.kwargs["context"].check_hostname)

    @patch("subtitle_providers.http.client.HTTPSConnection")
    def test_certificate_error_not_retried(self,conn):
        conn.return_value.request.side_effect=ssl.SSLCertVerificationError("private details")
        with self.assertRaisesRegex(ProviderError,"Provider TLS failure"):
            request_json("www.podnapisi.net","/subtitles/search/advanced",{}, {})
        conn.assert_called_once()

    @patch("subtitle_download.http.client.HTTPSConnection")
    def test_download_retry_at_most_once(self,conn):
        conn.return_value.request.side_effect=weak_dh()
        with self.assertRaisesRegex(ProviderError,"Download TLS failure"):
            request_bytes(POD_URL,"www.podnapisi.net")
        self.assertEqual(conn.call_count,2)

    @patch("subtitle_providers.http.client.HTTPSConnection")
    def test_other_provider_never_retries_tls(self,conn):
        conn.return_value.request.side_effect=weak_dh()
        with self.assertRaisesRegex(ProviderError,"Provider TLS failure"):
            request_json("api.subdl.com","/api/v1/subtitles",{}, {})
        conn.assert_called_once()
