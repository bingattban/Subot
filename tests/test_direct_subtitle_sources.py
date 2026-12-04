"""Offline contracts for direct OpenSubtitles and Podnapisi sources."""
from unittest import TestCase
from unittest.mock import Mock, patch
from providers import MovieIdentity, ProviderRegistry, ProviderError, ProviderAuthError
from subtitle_providers import OpenSubtitlesProvider, PodnapisiProvider
from subtitle_download import request_bytes, download_best
from runtime_diagnostics import movie_search_configuration

MOVIE=MovieIdentity("Example",2010,42,"tt1234567")
DATA="1\n00:00:01,000 --> 00:00:02,000\nمرحبا\n".encode()
LINK="https://www.opensubtitles.com/download/"+"A"*64+"/subfile/Example.srt"

def os_row(lang="ar",imdb=1234567,**extra):
    return {"id":"999","attributes":dict(language=lang,feature_details={"feature_type":"Movie","imdb_id":imdb,"tmdb_id":42,"year":2010},
              files=[{"file_id":17}],machine_translated=False,**extra)}

def pod_row(lang="ar"):
    return dict(id="p123",language=lang,movie={"title":"Example","year":2010,"type":"movie"},flags=[])

class ExtraProviders(TestCase):
    def test_opensubtitles_login_search_file_id_and_no_credentials_in_link(self):
        calls=[]
        def transport(host,method,path,params,headers,payload):
            calls.append((host,path,params,headers,payload))
            if path.endswith("login"):
                return {"token":"synthetic.jwt","base_url":"vip-api.opensubtitles.com"}
            if path.endswith("download"):
                self.assertEqual(payload,{"file_id":17})
                return {"link":LINK}
            return {"data":[os_row()],"total_pages":1}
        dl=Mock(return_value=DATA)
        p=OpenSubtitlesProvider("key","user","password",transport,dl)
        result=download_best(ProviderRegistry([p]).search(MOVIE))
        self.assertEqual(result.data,DATA)
        self.assertEqual(len(calls),4)
        self.assertTrue(all(x[0]=="vip-api.opensubtitles.com" for x in calls[1:]))
        self.assertEqual(calls[1][2]["imdb_id"],1234567)
        dl.assert_called_once_with(LINK,"www.opensubtitles.com","")

    def test_os_wrong_movie_machine_generated_and_multifile_rejected(self):
        for row in (os_row(imdb=7654321),os_row(ai_translated=True)):
            self.assertEqual(OpenSubtitlesProvider._candidate(MOVIE,row),[])
        row=os_row()
        row["attributes"]["files"].append({"file_id":18})
        self.assertEqual(OpenSubtitlesProvider._candidate(MOVIE,row),[])

    def test_os_rejects_untrusted_login_host(self):
        p=OpenSubtitlesProvider("key","user","password",Mock(return_value={"token":"token","base_url":"evil.invalid"}))
        with self.assertRaises(ProviderAuthError):
            p.search(MOVIE)

    def test_os_signed_link_cannot_escape_host(self):
        p=OpenSubtitlesProvider("key","user","password",Mock(side_effect=[
            {"token":"token"},{"link":LINK.replace("www.opensubtitles.com","evil.invalid")}]),Mock())
        candidate=OpenSubtitlesProvider._candidate(MOVIE,os_row())[0]
        with self.assertRaises(ProviderError):
            p.download(candidate)
        p._download_transport.assert_not_called()

    def test_pod_exact_title_year_and_download(self):
        wrong=pod_row()
        wrong["movie"]=dict(wrong["movie"],year=2011)
        wrong["id"]="wrong"
        dl=Mock(return_value=DATA)
        p=PodnapisiProvider(True,Mock(return_value={"data":[pod_row(),wrong],"page":1,"all_pages":1}),dl)
        result=download_best(ProviderRegistry([p]).search(MOVIE))
        self.assertEqual(result.data,DATA)
        dl.assert_called_once_with("https://www.podnapisi.net/subtitles/p123/download?container=zip","www.podnapisi.net","")
        self.assertEqual(p._transport.call_count,2)

    def test_pod_cap_is_partial_and_no_title_only(self):
        p=PodnapisiProvider(True,Mock(return_value={"data":[pod_row()],"all_pages":99}))
        self.assertTrue(p.search(MOVIE).incomplete)
        self.assertEqual(p._transport.call_count,6)
        self.assertEqual(p.search(MovieIdentity("Example",None,42)).candidates,())

    @patch("subtitle_download.http.client.HTTPSConnection")
    def test_new_download_hosts_reject_keys_and_unapproved_paths(self,conn):
        for url,host,key in ((LINK,"www.opensubtitles.com","secret"),
                (LINK.replace("Example.srt","%2fetc"),"www.opensubtitles.com",""),
                ("https://www.podnapisi.net/subtitles/p123/download?container=rar","www.podnapisi.net","")):
            with self.assertRaises(ProviderError):
                request_bytes(url,host,key)
        conn.assert_not_called()

    def test_configuration_switches_and_missing_credentials(self):
        env={"MOVIE_SEARCH_ENABLED":"1","OPENSUBTITLES_API_KEY":"k","OPENSUBTITLES_USERNAME":"u","OPENSUBTITLES_PASSWORD":"p"}
        self.assertTrue(movie_search_configuration(env)["opensubtitles"])
        self.assertTrue(movie_search_configuration(env)["podnapisi"])
        self.assertFalse(movie_search_configuration(dict(env,OPENSUBTITLES_PASSWORD=""))["opensubtitles"])
        self.assertFalse(movie_search_configuration(dict(env,PODNAPISI_ENABLED="0"))["podnapisi"])

    def test_new_source_language_priority_unchanged(self):
        os=OpenSubtitlesProvider("key","user","password",Mock(side_effect=[{"token":"token"},{"data":[os_row("en")],"total_pages":1},{"data":[os_row("en")],"total_pages":1}]))
        pod=PodnapisiProvider(True,Mock(return_value={"data":[pod_row()],"all_pages":1}))
        ranked=ProviderRegistry([os,pod]).search(MOVIE)
        self.assertEqual([x.language.code for x in ranked.candidates],["ar","en"])
