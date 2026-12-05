"""Structured owner-only runtime report; no media, network or real secrets."""
import os
from types import SimpleNamespace as NS
from unittest import TestCase, IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch
from concurrent.futures import ThreadPoolExecutor
from runtime_safety import RuntimeEvents, runtime_report_command

class EventTests(TestCase):
    def test_fixed_vocabulary_and_no_arbitrary_payload(self):
        events=RuntimeEvents()
        events.record("subsource","download","provider_error",detail="rejected_link HTTP 301",count=89,elapsed=.5)
        events.record("video","metadata","failed",detail="https://secret.invalid/key")
        events.record("secret-title","search","ok")
        events.record("video","secret-filename","ok")
        events.record("video","search","secret-error")
        events.record("video","search","failed",count="secret-token",elapsed=float("nan"))
        report=events.report()
        self.assertIn("rejected_link HTTP 301",report)
        self.assertIn("count=89",report)
        self.assertIn("elapsed=0.50s",report)
        self.assertNotIn("secret",report)
        self.assertIn("Events retained: 3",report)

    def test_bounded_thread_safe_ring(self):
        events=RuntimeEvents(5)
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda n:events.record("wyzie","search","ok",count=n),range(100)))
        report=events.report()
        self.assertIn("Events retained: 5; total since process start: 100",report)
        self.assertEqual(report.count("| wyzie | search | ok"),5)

class ReportCommandTests(IsolatedAsyncioTestCase):
    def update(self,user=123,kind="private"):
        return NS(effective_user=NS(id=user),effective_chat=NS(type=kind),
                  message=NS(reply_document=AsyncMock(),reply_text=AsyncMock()))

    async def test_denies_unconfigured_wrong_owner_and_group(self):
        for env,user,kind in (({},123,"private"),({"BOT_OWNER_ID":"bad"},123,"private"),
                              ({"BOT_OWNER_ID":"123"},456,"private"),({"BOT_OWNER_ID":"123"},123,"group")):
            u=self.update(user,kind)
            with patch.dict(os.environ,env,clear=True):
                await runtime_report_command(u,None)
            u.message.reply_document.assert_not_called()
            u.message.reply_text.assert_not_called()

    async def test_file_snapshot_and_cooldown(self):
        u=self.update()
        captured=[]
        async def send(**kwargs):
            captured.append(kwargs["document"].read().decode("utf-8"))
            self.assertEqual(kwargs["filename"],"subot-runtime-report.txt")
        u.message.reply_document.side_effect=send
        with patch.dict(os.environ,{"BOT_OWNER_ID":"123"},clear=True), patch("runtime_safety._last_report",None), patch("runtime_safety.monotonic",return_value=100):
            await runtime_report_command(u,None)
            await runtime_report_command(u,None)
        self.assertEqual(len(captured),1)
        self.assertIn("Process-local only",captured[0])
        u.message.reply_text.assert_awaited_once()
