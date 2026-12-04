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
