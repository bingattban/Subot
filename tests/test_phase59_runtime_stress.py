"""Concurrent archive stress, idle expiry and cancellation-safe log export."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import logging
import os
from types import SimpleNamespace as NS
from unittest import TestCase, IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

import runtime_safety as safety


def record(n):
    return logging.LogRecord("subtitle_service", logging.INFO, "", 1,
                             "synthetic record %d", (n,), None)


class RuntimeStressTests(TestCase):
    def test_concurrent_archive_is_bounded_and_all_expired_bytes_are_removed(self):
        now = 100.0
        archive = safety.RollingRuntimeLog(clock=lambda: now, max_bytes=32768,
                                           max_records=128, max_record_bytes=256)
        def capture(i):
            archive.handle(record(i))
            rows, _, _, _ = archive.snapshot()
            self.assertLessEqual(len(rows),128)
            self.assertLessEqual(sum(map(len,rows)),32768)
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(capture,range(800)))
        rows,dropped,truncated,errors=archive.snapshot()
        self.assertEqual((len(rows),dropped,truncated,errors),(128,672,0,0))
        self.assertEqual(len(set(rows)),128)
        self.assertEqual(archive._bytes,sum(map(len,rows)))
        now += safety.LOG_RETENTION_SECONDS
        archive.purge()
        self.assertEqual(len(archive._rows),0)
        self.assertEqual(archive._bytes,0)

    def test_idle_janitor_expires_both_buffers_without_export_or_new_records(self):
        now = 100.0
        archive=safety.RollingRuntimeLog(clock=lambda:now)
        events=safety.RuntimeEvents()
        def tick(delay):
            nonlocal now
            self.assertEqual(delay,1)
            if now==100.0:
                now+=safety.LOG_RETENTION_SECONDS-1
                return False
            if now==100.0+safety.LOG_RETENTION_SECONDS-1:
                self.assertEqual(len(archive._rows),1)
                self.assertEqual(len(events._events),1)
                now+=1
                return False
            self.assertEqual(len(archive._rows),0)
            self.assertEqual(archive._bytes,0)
            self.assertEqual(len(events._events),0)
            return True
        with patch("runtime_safety.monotonic",side_effect=lambda:now):
            archive.handle(record(1))
            events.record("video","processing","ok")
            stop=Mock()
            stop.wait.side_effect=tick
            safety._purge_runtime_logs(stop,archive,events)
        self.assertEqual(stop.wait.call_count,3)


class LogCancellationTests(IsolatedAsyncioTestCase):
    def update(self):
        return NS(effective_user=NS(id=123),effective_chat=NS(type="private"),
                  message=NS(reply_text=AsyncMock(),reply_document=AsyncMock()))

    async def test_cancelled_compression_keeps_slot_until_worker_finishes(self):
        entered=asyncio.Event()
        finish=asyncio.Event()
        disposed=asyncio.Event()
        now=100.0
        class Document(BytesIO):
            def close(self):
                super().close()
                disposed.set()
        document=Document(b"synthetic ZIP")
        async def compress(fn):
            entered.set()
            await finish.wait()
            return document,"fixture.zip"
        u=self.update()
        with patch.dict(os.environ,{"BOT_OWNER_ID":"123"},clear=True), \
             patch("runtime_safety._logs_last",None), \
             patch("runtime_safety._logs_active",False), \
             patch("runtime_safety.monotonic",side_effect=lambda:now), \
             patch("runtime_safety.asyncio.to_thread",side_effect=compress) as thread:
            first=asyncio.create_task(safety.runtime_logs_command(u,None))
            try:
                await asyncio.wait_for(entered.wait(),2)
                first.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await first
                self.assertTrue(safety._logs_active)
                self.assertFalse(document.closed)
                now+=31
                await safety.runtime_logs_command(u,None)
                u.message.reply_text.assert_awaited_once()
                u.message.reply_document.assert_not_awaited()
                thread.assert_called_once()
                finish.set()
                await asyncio.wait_for(disposed.wait(),2)
                self.assertTrue(document.closed)
                self.assertFalse(safety._logs_active)
            finally:
                finish.set()
                if not first.done():
                    first.cancel()
                    await asyncio.gather(first,return_exceptions=True)

    async def test_cancelled_upload_closes_document_and_releases_slot(self):
        entered=asyncio.Event()
        document=BytesIO(b"synthetic ZIP")
        archive=Mock()
        archive.zip_snapshot.return_value=(document,"fixture.zip")
        u=self.update()
        async def send(**kwargs):
            entered.set()
            await asyncio.Event().wait()
        u.message.reply_document.side_effect=send
        with patch.dict(os.environ,{"BOT_OWNER_ID":"123"},clear=True), \
             patch("runtime_safety._runtime_log",archive), \
             patch("runtime_safety._logs_last",None), \
             patch("runtime_safety._logs_active",False):
            task=asyncio.create_task(safety.runtime_logs_command(u,None))
            try:
                await asyncio.wait_for(entered.wait(),2)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assertTrue(document.closed)
                self.assertFalse(safety._logs_active)
                archive.zip_snapshot.assert_called_once()
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task,return_exceptions=True)
