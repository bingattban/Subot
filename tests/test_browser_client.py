import json
import unittest
from unittest.mock import patch, Mock
from browser_client import BrowserSettings, browser_hints, resolve_candidates, select_candidates
from video_selection import VideoChoices, candidate_from_info
from video_duration import MAX_VIDEO_SECONDS

PAGE = "https://example.com/video"
A = "https://example.com/a.mp4"
B = "https://example.com/b.mp4"
ENV = {"SUBOT_BROWSER_ENABLED":"1",
       "SUBOT_BROWSER_URL":"https://browser.example.workers.dev/v1/browser",
       "SUBOT_BROWSER_TOKEN":"x"*32,
       "SUBOT_BROWSER_MEDIA_MAP":json.dumps({PAGE:[A,B]})}


def candidate(url, seconds):
    return candidate_from_info({"id":url[-5:], "extractor_key":"Generic",
                                "title":"Film", "duration":seconds}, url)


class BrowserClientTests(unittest.TestCase):
    def test_default_and_invalid_config_no_network(self):
        self.assertEqual(BrowserSettings.from_env({}).state,"disabled")
        for urls in ([A,"https://other.com/x.mp4"], [A+"?sig=private"],
                     ["https://127.0.0.1/a.mp4"], [A,A], []):
            env = dict(ENV,SUBOT_BROWSER_MEDIA_MAP=json.dumps({PAGE:urls}))
            self.assertEqual(BrowserSettings.from_env(env).state,"invalid")
        settings = BrowserSettings.from_env(ENV)
        self.assertEqual(settings.state,"configured")
        self.assertNotIn(ENV["SUBOT_BROWSER_TOKEN"],repr(settings))
        self.assertNotIn(PAGE,repr(settings))
        with patch("browser_client.http.client.HTTPSConnection") as connection:
            self.assertEqual(browser_hints(settings,PAGE+"?private=1"),())
            self.assertEqual(browser_hints(BrowserSettings.from_env({}),PAGE),())
            connection.assert_not_called()

    @patch("browser_client.http.client.HTTPSConnection")
    def test_hints_intersect_exact_mapping_and_ignore_metadata(self, connection):
        response=connection.return_value.getresponse.return_value
        response.status=200
        response.read.return_value=json.dumps({"verified":False,"candidates":[
            {"url":B,"duration":1},{"url":"https://other.com/x.mp4"},
            {"url":A,"title":"fake","duration":1},{"url":A}]}).encode()
        settings=BrowserSettings.from_env(ENV)
        verify=Mock(side_effect=lambda url:candidate(url,MAX_VIDEO_SECONDS+1 if url==A else 40))
        options=resolve_candidates(settings,PAGE,verify)
        self.assertEqual([x[0] for x in options],[A,B])
        self.assertTrue(options[0][1].long)
        self.assertEqual(select_candidates(options),(options[1],()))
        self.assertEqual(verify.call_count,2)
        self.assertEqual(connection.call_args.args,("browser.example.workers.dev",))
        conn=connection.return_value
        self.assertEqual(conn.request.call_args.args,("POST","/v1/browser"))
        self.assertEqual(json.loads(conn.request.call_args.kwargs["body"]),{"url":PAGE})
        conn.close.assert_called_once()

    @patch("browser_client.http.client.HTTPSConnection")
    def test_no_redirect_auth_or_unverified_schema_retries(self, connection):
        conn=connection.return_value
        response=conn.getresponse.return_value
        settings=BrowserSettings.from_env(ENV)
        for status in (302,400,401,403,429,503):
            response.status=status
            self.assertEqual(browser_hints(settings,PAGE),())
        response.read.assert_not_called()
        response.status=200
        for value in (b"x"*32769,b"not JSON",b'{"verified":true,"candidates":[]}',b"[]"):
            response.read.return_value=value
            self.assertEqual(browser_hints(settings,PAGE),())
        self.assertEqual(conn.request.call_count,10)

    @patch("browser_client.browser_hints",return_value=(A,B))
    def test_verification_failure_is_not_a_candidate(self, hints):
        options=resolve_candidates(BrowserSettings.from_env(ENV),PAGE,
                                   lambda url:None if url==A else candidate(url,None))
        self.assertEqual(len(options),1)
        self.assertEqual(select_candidates(options),(None,options))

    def test_exact_duration_boundary_and_atomic_choice_group(self):
        options=((A,candidate(A,MAX_VIDEO_SECONDS+1)),(B,candidate(B,None)))
        self.assertEqual(select_candidates(options),(None,options))
        short=((A,candidate(A,MAX_VIDEO_SECONDS)),options[1])
        self.assertEqual(select_candidates(short),(short[0],()))
        state=VideoChoices()
        first,second=state.offer_many((1,2),options)
        self.assertIsNone(state.consume((1,3),first,"select"))
        self.assertEqual(state.consume((1,2),second,"select").url,B)
        self.assertIsNone(state.consume((1,2),first,"select"))
        self.assertIsNone(state.consume((1,2),second,"select"))

    def test_manifests_and_log_secrets(self):
        from runtime_safety import FINGERPRINT_FILES, SecretFormatter
        from tools.publish_space import MANAGED, PRIVATE
        import logging
        import os
        self.assertEqual(FINGERPRINT_FILES.count("browser_client.py"),1)
        self.assertEqual(MANAGED.count("browser_client.py"),1)
        self.assertFalse(set(MANAGED)&set(PRIVATE))
        with patch.dict(os.environ,ENV,clear=True):
            record=logging.LogRecord("test",logging.WARNING,"",1,"%s %s %s",
                (ENV["SUBOT_BROWSER_TOKEN"],ENV["SUBOT_BROWSER_URL"],ENV["SUBOT_BROWSER_MEDIA_MAP"]),None)
            result=SecretFormatter().format(record)
            for key in ("SUBOT_BROWSER_TOKEN","SUBOT_BROWSER_URL","SUBOT_BROWSER_MEDIA_MAP"):
                self.assertNotIn(ENV[key],result)


if __name__=="__main__":
    unittest.main()
