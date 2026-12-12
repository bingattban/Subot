"""Phase 97B part 3: offline caption and ordinary delivery diagnostics."""
import ast
import asyncio
import io
import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, Mock, patch

from runtime_safety import RuntimeEvents
import test_phase89_caption_qualification as caption_harness


class CaptionEvidenceTests(TestCase):
    def setUp(self):
        # Reuse the existing isolated production-method harness without
        # importing its TestCase into this module's discovery namespace.
        self.h = caption_harness.CaptionQualificationTests()
        self.addCleanup(self.h.doCleanups)
        self.h.setUp()
        self.h.s._extract_video_metadata.return_value = {
            "duration": 60, "subtitles": {"en": [{"ext": "srt"}]}}
        self.url = "https://example.invalid/private-fixture"

    def test_no_file_is_not_a_validated_caption(self):
        self.assertIsNone(self.h.s._download_subtitles(self.url, ["en"]))
        self.assertIn("| video | download | failed | caption_no_file", self.h.events.report())

    def test_invalid_caption_is_distinct(self):
        def process(*args, **kwargs):
            (self.h.folder / "fixture.srt").write_text("private fixture", encoding="utf-8")
        self.h.client.process_ie_result.side_effect = process
        self.h.s._parse_srt_blocks.side_effect = ValueError("private fixture")
        self.assertIsNone(self.h.s._download_subtitles(self.url, ["en"]))
        report = self.h.events.report()
        self.assertIn("| video | cue_validation | failed | caption_no_valid_output", report)
        self.assertNotIn("private fixture", report)

    def test_validated_caption_records_success(self):
        def process(*args, **kwargs):
            (self.h.folder / "fixture.srt").write_text("fixture", encoding="utf-8")
        self.h.client.process_ie_result.side_effect = process
        self.assertIsNotNone(self.h.s._download_subtitles(self.url, ["en"]))
        self.assertIn("| video | cue_validation | ok | caption_validated", self.h.events.report())

    def test_download_exception_does_not_echo_raw_error(self):
        self.h.client.process_ie_result.side_effect = RuntimeError("private fixture")
        with self.assertLogs(level="ERROR") as logs:
            self.assertIsNone(self.h.s._download_subtitles(self.url, ["en"]))
        self.assertIn("| video | download | failed | caption_download_failed", self.h.events.report())
        self.assertNotIn("private fixture", " ".join(logs.output))

    def test_conversion_timeout_has_fixed_reason(self):
        self.h.folder.mkdir()
        path = self.h.folder / "fixture.vtt"
        path.write_text("fixture", encoding="utf-8")
        with patch("subprocess.run", side_effect=subprocess.TimeoutExpired("private fixture", 120)):
            self.assertIsNone(self.h.convert(path))
        self.assertIn("| video | cue_validation | failed | caption_conversion_timeout", self.h.events.report())


class DeliveryEvidenceTests(IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1]
        tree = ast.parse((root / "handlers.py").read_text(encoding="utf-8"))
        nodes = [n for n in tree.body if isinstance(n, ast.AsyncFunctionDef)
                 and n.name in {"_send_outputs", "_send_saved_outputs"}]
        self.store = Mock()
        self.store.mark_sent.return_value = True
        self.store.finish_delivery.return_value = True
        async def run(fn, *args, **kwargs):
            return fn(*args, **kwargs)
        self.env = dict(Update=object, _run_service=run, io=io, os=os,
                        subtitle_service=NS(resume_store=self.store))
        exec(compile(ast.Module(body=nodes, type_ignores=[]), "<delivery>", "exec"), self.env)
        self.update = NS(message=NS(reply_document=AsyncMock()))
        self.snapshot = ("private-title", "private-caption",
                         {kind: b"fixture" for kind in ("srt", "vtt", "txt")}, 1)
        self.events = RuntimeEvents()
        p = patch("runtime_safety.runtime_events", self.events)
        p.start()
        self.addCleanup(p.stop)

    async def send_saved(self):
        await self.env["_send_saved_outputs"](self.update, "private-key", self.snapshot)

    async def test_resume_success_counts_only_new_sends(self):
        await self.send_saved()
        self.assertEqual(self.update.message.reply_document.await_count, 2)
        self.assertIn("| video | delivery | ok | count=2", self.events.report())
        self.assertNotIn("private-", self.events.report())

    async def test_transport_and_acknowledgement_are_distinct(self):
        self.update.message.reply_document.side_effect = RuntimeError("private-error")
        with self.assertRaises(RuntimeError):
            await self.send_saved()
        self.store.mark_sent.assert_not_called()
        self.update.message.reply_document.side_effect = None
        self.store.mark_sent.return_value = False
        with self.assertRaises(RuntimeError):
            await self.send_saved()
        report = self.events.report()
        self.assertIn("| video | delivery | failed | delivery_failed | count=0", report)
        self.assertIn("| video | delivery | failed | delivery_ack_failed | count=1", report)
        self.assertNotIn("private-error", report)
        self.store.finish_delivery.assert_not_called()

    async def test_cancellation_propagates(self):
        self.update.message.reply_document.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await self.send_saved()
        self.store.mark_sent.assert_not_called()
        self.assertIn("| video | delivery | cancelled | delivery_cancelled | count=0", self.events.report())

    async def test_finalization_failure_does_not_resend(self):
        self.snapshot = (*self.snapshot[:3], 7)
        self.store.finish_delivery.return_value = False
        with self.assertRaises(RuntimeError):
            await self.send_saved()
        self.update.message.reply_document.assert_not_awaited()
        self.assertIn("| video | delivery | failed | delivery_finalize_failed | count=0", self.events.report())

    async def test_outbox_save_failure_never_bypassed(self):
        self.store.save_outputs.return_value = False
        with self.assertRaises(RuntimeError):
            await self.env["_send_outputs"](self.update, {}, "private-name", "private-caption", "private-key")
        self.update.message.reply_document.assert_not_awaited()
        self.assertIn("| video | delivery | failed | delivery_outbox_failed", self.events.report())

    async def test_missing_file_blocks_all_sends(self):
        with TemporaryDirectory() as folder:
            srt = Path(folder) / "fixture.srt"
            srt.write_text("fixture", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                await self.env["_send_outputs"](self.update, {"srt": str(srt)}, "private-name", "private-caption")
        self.update.message.reply_document.assert_not_awaited()
        self.assertIn("| video | output_validation | failed | output_files_invalid", self.events.report())
