"""Offline regression tests for the explicit live probe and owner guard."""
import os
from types import SimpleNamespace as NS
from unittest import TestCase, IsolatedAsyncioTestCase
from unittest.mock import Mock, AsyncMock, patch
from movie_search_service import MovieSearchService
from movie_metadata import MovieChoice, MovieMatches
from movie_telegram import MovieTelegram
from providers import MovieIdentity, SubtitleCandidate, ProviderRegistry, ProviderBatch, ProviderAuthError, ProviderRateLimitError, ProviderError

MOVIE = MovieIdentity("Inception",2010,27205,"tt1375666")
CHOICE = MovieChoice(27205,"Inception","Inception",2010)
DATA = b"1\n00:00:01,000 --> 00:00:02,000\nHello\n"

def provider(key):
    p=Mock()
    p.key=key
    p.configured.return_value=True
    p.search.return_value=ProviderBatch((SubtitleCandidate(MOVIE,"en","one"),))
    p.download.return_value=DATA
    return p

class ProbeTests(TestCase):
    def setUp(self):
        self.r=Mock()
        self.r.search.return_value=MovieMatches((CHOICE,),CHOICE,False)
        self.r.resolve.return_value=MOVIE
        self.a,self.b,self.c=[provider(k) for k in ("subdl","subsource","wyzie")]
        self.s=MovieSearchService(self.r,ProviderRegistry([self.a,self.b,self.c]))

    def test_each_provider_downloaded_independently_and_cache_bypassed(self):
        for _ in range(2):
            report=self.s.probe_providers()
            self.assertIn("TMDB: ناجح",report)
            self.assertEqual(report.count("تنزيل: ناجح"),3)
            self.assertNotIn("Hello",report)
        for p in (self.a,self.b,self.c):
            self.assertEqual(p.search.call_count,2)
            self.assertEqual(p.download.call_count,2)

    def test_independent_failures_and_safe_report(self):
        self.r.search.side_effect=ProviderAuthError("secret-tmdb")
        self.a.search.side_effect=ProviderRateLimitError("secret-quota")
        self.b.download.return_value=b"<html>secret-response</html>"
        self.c.configured.return_value=False
        report=self.s.probe_providers()
        for phrase in ("TMDB: فشل المصادقة","Subdl: حد الطلبات","تنزيل: خطأ","Wyzie: غير مهيأ"):
            self.assertIn(phrase,report)
        self.assertNotIn("secret",report)
        self.b.search.assert_called_once_with(MOVIE)
        self.a.download.assert_not_called()
        self.c.search.assert_not_called()

    def test_safe_http_and_payload_details(self):
        self.a.search.side_effect=ProviderError("OpenSubtitles unexpected redirect", http_status=301)
        self.b.download.side_effect=ProviderError("Download HTTP failure", http_status=503)
        self.c.download.side_effect=ProviderError("secret upstream response", http_status="secret")
        report=self.s.probe_providers()
        for phrase in ("redirect HTTP 301", "http HTTP 503", "unspecified"):
            self.assertIn(phrase, report)
        self.assertNotIn("secret", report)

    def test_partial_numeric_diagnostics_only(self):
        self.a.search.return_value=ProviderBatch((),True,"rows=30 accepted=0 rejected_path=30 rejected_episode=0 rejected_language=0")
        self.b.search.return_value=ProviderBatch((),True,"secret URL")
        report=self.s.probe_providers()
        self.assertIn("rows=30 accepted=0 rejected_path=30",report)
        self.assertNotIn("secret",report)

    def test_only_one_candidate_downloaded_on_success(self):
        self.a.search.return_value=ProviderBatch(tuple(SubtitleCandidate(MOVIE,"en",str(i)) for i in range(20)))
        self.s.probe_providers()
        self.a.download.assert_called_once()

    def test_recoverable_failure_tries_one_distinct_alternative(self):
        self.a.search.return_value=ProviderBatch(tuple(
            SubtitleCandidate(MOVIE,"ar",str(i)) for i in range(20)))
        self.a.download.side_effect=[ProviderError("Download HTTP failure",http_status=404),DATA]
        report=self.s.probe_providers()
        self.assertIn("http HTTP 404",report)
        self.assertIn("نجحت عينة بديلة",report)
        self.assertIn("محاولة 2",report)
        self.assertEqual(self.a.download.call_count,2)
        self.assertEqual([c.args[0].subtitle_id for c in self.a.download.call_args_list],["0","1"])

    def test_both_samples_fail_with_strict_limit(self):
        self.a.search.return_value=ProviderBatch(tuple(
            SubtitleCandidate(MOVIE,"ar",str(i)) for i in range(20)))
        self.a.download.side_effect=ProviderError("private-body")
        report=self.s.probe_providers()
        self.assertEqual(self.a.download.call_count,2)
        self.assertNotIn("private-body",report)
        self.assertNotIn("نجحت عينة بديلة",report)

    def test_terminal_failure_does_not_retry(self):
        from providers import ProviderConfigError
        self.a.search.return_value=ProviderBatch(tuple(
            SubtitleCandidate(MOVIE,"ar",str(i)) for i in range(20)))
        for error in (ProviderAuthError("private-auth"),ProviderRateLimitError("private-quota"),
                      ProviderConfigError("private-config"),RuntimeError("private-internal")):
            with self.subTest(error=type(error).__name__):
                self.a.download.reset_mock()
                self.a.download.side_effect=error
                report=self.s.probe_providers()
                self.a.download.assert_called_once()
                self.assertNotIn("private-",report)

    def test_same_priority_different_upstream_is_preferred(self):
        self.c.search.return_value=ProviderBatch((
            SubtitleCandidate(MOVIE,"ar","one",downloads=20,upstream_source="a"),
            SubtitleCandidate(MOVIE,"ar","two",downloads=19,upstream_source="a"),
            SubtitleCandidate(MOVIE,"ar","three",downloads=18,upstream_source="b"),
            SubtitleCandidate(MOVIE,"en","four",downloads=30,upstream_source="c")))
        self.c.download.side_effect=[ProviderError("Download HTTP failure"),DATA]
        report=self.s.probe_providers()
        self.assertEqual([c.args[0].subtitle_id for c in self.c.download.call_args_list],["one","three"])
        self.assertIn("نجحت عينة بديلة",report)

class CommandTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.s=Mock()
        self.s.probe_providers.return_value="safe report"
        self.bot=MovieTelegram(self.s,clock=lambda:0)

    def update(self,user=123,kind="private"):
        return NS(message=NS(reply_text=AsyncMock()),effective_user=NS(id=user),
                  effective_chat=NS(id=1,type=kind))

    async def test_requires_configured_owner_even_directly(self):
        for env,user,kind in (({},123,"private"),({"BOT_OWNER_ID":"123"},456,"private"),
                              ({"BOT_OWNER_ID":"123"},123,"group"),({"BOT_OWNER_ID":"bad"},123,"private")):
            with patch.dict(os.environ,env,clear=True):
                await self.bot.test_providers(self.update(user,kind),None)
        self.s.probe_providers.assert_not_called()

    async def test_owner_command_and_cooldown(self):
        u=self.update()
        with patch.dict(os.environ,{"BOT_OWNER_ID":"123"},clear=True):
            await self.bot.test_providers(u,None)
            await self.bot.test_providers(u,None)
        self.s.probe_providers.assert_called_once()
        self.assertIn("60",u.message.reply_text.call_args.args[0])
        self.assertFalse(self.bot._active)

    async def test_busy_owner_no_probe(self):
        self.bot._active.add((1,123))
        with patch.dict(os.environ,{"BOT_OWNER_ID":"123"},clear=True):
            await self.bot.test_providers(self.update(),None)
        self.s.probe_providers.assert_not_called()
