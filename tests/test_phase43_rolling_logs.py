"""Six-hour in-memory logs: expiry, privacy, bounds and Telegram export."""
import asyncio
import logging
import os
import zipfile
from io import BytesIO
from types import SimpleNamespace as NS
from unittest import TestCase, IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch
from runtime_safety import (LOG_RETENTION_SECONDS, RollingRuntimeLog, RuntimeEvents,
                            runtime_logs_command)


def record(message, args=()):
    return logging.LogRecord("subtitle_service", logging.INFO, "", 1, message, args, None)


class RuntimeArchiveTests(TestCase):
    def setUp(self):
        self.now = 100.0
        self.archive = RollingRuntimeLog(clock=lambda: self.now)

    def test_expiry_boundary_and_idle_purge(self):
        self.archive.handle(record("first"))
        self.now += LOG_RETENTION_SECONDS - 1
        self.archive.handle(record("second"))
        self.assertEqual(len(self.archive.snapshot()[0]), 2)
        self.now += 1
        self.archive.purge()
        self.assertEqual(len(self.archive._rows), 1)
        self.assertIn(b"second", self.archive.snapshot()[0][0])
        self.now += LOG_RETENTION_SECONDS
        self.assertEqual(self.archive.snapshot()[0], ())
        self.assertEqual(self.archive._bytes, 0)

    def test_real_zip_redacts_credentials_urls_and_tracebacks(self):
        with patch.dict(os.environ, {"BOT_TOKEN":"123456:synthetic-private-token-12345",
                                     "EXTRA_API_KEY":"secret/key+value"}, clear=True):
            self.archive.handle(record("url=https://example.invalid/private?sig=secret; api_key=unknown-secret"))
            self.archive.handle(record("encoded=%s", ("secret%2Fkey%2Bvalue",)))
            self.archive.handle(record("Cookie: session=unknown-cookie"))
            try:
                raise RuntimeError("123456:synthetic-private-token-12345")
            except RuntimeError:
                import sys
                error = record("failure")
                error.exc_info = sys.exc_info()
                self.archive.handle(error)
        document, name = self.archive.zip_snapshot()
        with document, zipfile.ZipFile(document) as archive:
            text = archive.read("subot-runtime.log").decode("utf-8")
        self.assertTrue(name.endswith(".zip"))
        self.assertIn("UTC+03:00", text)
        self.assertIn("+03:00 | INFO", text)
        self.assertIn("Traceback", text)
        self.assertIn("RuntimeError", text)
        self.assertIn("Records retained: 4", text)
        for secret in ("example.invalid","unknown-secret","secret%2Fkey%2Bvalue",
                       "unknown-cookie","synthetic-private-token"):
            self.assertNotIn(secret, text)

    def test_capacity_and_oversized_records_are_disclosed(self):
        archive = RollingRuntimeLog(clock=lambda: self.now, max_bytes=180,
                                    max_records=2, max_record_bytes=100)
        archive.handle(record("x"*2000))
        archive.handle(record("y"*2000))
        archive.handle(record("z"*2000))
        rows, dropped, truncated, errors = archive.snapshot()
        self.assertLessEqual(sum(map(len, rows)), 180)
        self.assertLessEqual(len(rows), 2)
        self.assertEqual(dropped, 2)
        self.assertEqual(truncated, 3)
        self.assertEqual(errors, 0)
        with archive.zip_snapshot()[0] as document, zipfile.ZipFile(document) as z:
            text=z.read("subot-runtime.log").decode()
        self.assertIn("Capacity evictions since process start: 2",text)
        self.assertIn("Oversized records truncated since process start: 3",text)

    def test_capture_error_never_stores_raw_record(self):
        with patch.object(self.archive, "format", side_effect=ValueError("private")):
            self.archive.handle(record("private payload"))
        self.assertEqual(self.archive.snapshot(), ((),0,0,1))

    def test_structured_report_expires_too(self):
        events=RuntimeEvents()
        with patch("runtime_safety.monotonic", side_effect=lambda:self.now):
            events.record("video","processing","failed")
            self.now += LOG_RETENTION_SECONDS
            events.purge()
            self.assertNotIn("| video | processing | failed",events.report())


class LogsCommandTests(IsolatedAsyncioTestCase):
    def update(self, user=123, kind="private"):
        return NS(effective_user=NS(id=user), effective_chat=NS(type=kind),
                  message=NS(reply_text=AsyncMock(), reply_document=AsyncMock()))

    async def test_owner_only_and_private(self):
        for env,user,kind in (({},123,"private"),({"BOT_OWNER_ID":"bad"},123,"private"),
                              ({"BOT_OWNER_ID":"123"},456,"private"),({"BOT_OWNER_ID":"123"},123,"group")):
            u=self.update(user,kind)
            with patch.dict(os.environ,env,clear=True):
                await runtime_logs_command(u,None)
            u.message.reply_document.assert_not_called()
            u.message.reply_text.assert_not_called()

    async def test_zip_download_and_cooldown(self):
        u=self.update()
        captured=[]
        async def send(**kwargs):
            document=kwargs["document"]
            self.assertFalse(document.closed)
            with zipfile.ZipFile(document) as z:
                captured.append(z.read("subot-runtime.log"))
            self.assertTrue(kwargs["filename"].endswith(".zip"))
        u.message.reply_document.side_effect=send
        archive=RollingRuntimeLog()
        archive.handle(record("safe test"))
        with patch.dict(os.environ,{"BOT_OWNER_ID":"123"},clear=True), \
             patch("runtime_safety._runtime_log",archive), \
             patch("runtime_safety._logs_last",None), \
             patch("runtime_safety._logs_active",False):
            await runtime_logs_command(u,None)
            await runtime_logs_command(u,None)
        self.assertEqual(len(captured),1)
        self.assertIn(b"safe test",captured[0])
        u.message.reply_text.assert_awaited_once()
        self.assertTrue(u.message.reply_document.call_args.kwargs["document"].closed)

    async def test_concurrent_export_and_send_error_release(self):
        u=self.update()
        entered=asyncio.Event()
        release=asyncio.Event()
        async def send(**kwargs):
            entered.set()
            await release.wait()
            raise RuntimeError("synthetic send failure")
        u.message.reply_document.side_effect=send
        with patch.dict(os.environ,{"BOT_OWNER_ID":"123"},clear=True), \
             patch("runtime_safety._runtime_log",RollingRuntimeLog()), \
             patch("runtime_safety._logs_last",None), \
             patch("runtime_safety._logs_active",False):
            first=asyncio.create_task(runtime_logs_command(u,None))
            await entered.wait()
            await runtime_logs_command(u,None)
            release.set()
            with self.assertRaises(RuntimeError):
                await first
            u.message.reply_document.assert_awaited_once()
            u.message.reply_text.assert_awaited_once()
            self.assertTrue(u.message.reply_document.call_args.kwargs["document"].closed)
            import runtime_safety
            self.assertFalse(runtime_safety._logs_active)

class ArgosNoiseRegressionTests(TestCase):
    def test_archive_filter_survives_library_logger_level_reset(self):
        archive = RollingRuntimeLog()
        library = logging.getLogger("argostranslate.utils")
        old_level, old_handlers, old_propagate = library.level, library.handlers[:], library.propagate
        try:
            library.handlers = [archive]
            library.propagate = False
            library.setLevel(logging.INFO)
            for _ in range(100):
                library.info("private-translated-text")
            library.warning("synthetic warning")
            library.error("synthetic error")
            archive.handle(record("application stage"))
            rows, dropped, truncated, errors = archive.snapshot()
            text = b"".join(rows).decode()
            self.assertEqual(len(rows), 3)
            self.assertEqual((dropped,truncated,errors),(0,0,0))
            self.assertNotIn("private-translated-text",text)
            self.assertIn("synthetic warning",text)
            self.assertIn("synthetic error",text)
            self.assertIn("application stage",text)
        finally:
            library.handlers = old_handlers
            library.propagate = old_propagate
            library.setLevel(old_level)

    def test_filter_is_namespace_exact_and_preserves_application_info(self):
        from runtime_safety import RuntimeNoiseFilter
        gate = RuntimeNoiseFilter()
        for name, level, expected in (
                ("argostranslate",logging.DEBUG,False),
                ("argostranslate.utils",logging.INFO,False),
                ("argostranslate.child",logging.WARNING,True),
                ("argostranslate_other",logging.INFO,True),
                ("subtitle_service",logging.INFO,True)):
            entry = logging.LogRecord(name,level,"",1,"synthetic",(),None)
            self.assertEqual(gate.filter(entry),expected)
