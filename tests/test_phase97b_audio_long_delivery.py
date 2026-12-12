"""Offline qualification of audio-stage and confirmed-long delivery evidence."""
import ast
import asyncio
import io
import logging
import secrets
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import TestCase, IsolatedAsyncioTestCase
from unittest.mock import Mock, AsyncMock, patch
import test_whisper_cache_reuse as whisper
from runtime_safety import RuntimeEvents
from video_duration import VideoDurationError
from long_video_delivery import KINDS


class AudioStageTests(TestCase):
    def setUp(self):
        self.h = whisper.WhisperCacheTests()
        self.h.setUp()
        self.addCleanup(self.h.doCleanups)
        self.h.s.zero_gpu = None

    def failure(self, stage, detail, error=RuntimeError):
        with self.assertRaises(error):
            self.h.run_job()
        report = self.h.env["runtime_events"].report()
        self.assertIn(f"| video | {stage} | failed | {detail}", report)
        self.assertNotIn("private-fixture", report)
        if stage != "transcribe":
            self.assertNotIn("| video | transcribe | failed", report)

    def test_download_failure(self):
        self.h.s._download_video_audio_only.return_value = None
        self.failure("download", "audio_acquisition_failed")
        self.h.s._get_whisper_model.assert_not_called()

    def test_duration_failure(self):
        self.h.env["check_audio_duration"].side_effect = VideoDurationError("private-fixture")
        self.failure("duration", "audio_duration_failed", VideoDurationError)
        self.h.s._transcribe_audio.assert_not_called()

    def test_decode_failure(self):
        self.h.s._transcribe_audio.side_effect = RuntimeError("private-fixture")
        self.failure("transcribe", "audio_decode_failed")
        self.h.s._translate_subtitle_content.assert_not_called()

    def test_translation_failure_after_decode(self):
        self.h.s._translate_subtitle_content.side_effect = RuntimeError("private-fixture")
        self.failure("translate", "audio_translation_failed")
        self.assertIn("| video | transcribe | ok", self.h.env["runtime_events"].report())
        self.h.s._generate_output_formats.assert_not_called()

    def test_output_failure_after_cached_transcript(self):
        self.h.s._read_transcript.return_value = (whisper.AR, "ar")
        self.h.s._generate_output_formats.side_effect = OSError("private-fixture")
        self.failure("processing", "audio_output_failed", OSError)
        self.h.s._download_video_audio_only.assert_not_called()

    def test_cache_failure(self):
        self.h.s._get_cached_outputs.side_effect = OSError("private-fixture")
        self.failure("processing", "audio_cache_failed", OSError)
        self.h.s._download_video_audio_only.assert_not_called()

    def test_cache_write_failure_not_decode_failure(self):
        self.h.s._store_cached_outputs.side_effect = OSError("private-fixture")
        self.failure("processing", "audio_cache_write_failed", OSError)


class LongDeliveryEvidenceTests(IsolatedAsyncioTestCase):
    def setUp(self):
        tree = ast.parse((Path(__file__).resolve().parents[1] / "handlers.py").read_text(encoding="utf-8"))
        node = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef)
                    and n.name == "_run_confirmed_long")
        self.store = Mock()
        self.store.read_long.return_value = ("private-url", "private-id", 18060, "private-title", 1)
        self.store.long_part.side_effect = lambda key, owner, part, kind: (b"fixture", kind == "srt")
        self.store.mark_long_sent.return_value = True
        self.store.finish_long.return_value = True
        self.registry = Mock()
        self.service = Mock(resume_store=self.store)
        self.message = NS(reply_text=AsyncMock(), reply_document=AsyncMock())
        self.update = NS(message=self.message)
        async def run(fn, *args, **kwargs):
            return fn(*args, **kwargs)
        self.env = dict(long_video_enabled=lambda: True, callback_owner=lambda u: (1, 2),
                        _resume_owner=lambda u: "private-owner", job_registry=self.registry,
                        job_semaphore=asyncio.Semaphore(1), subtitle_service=self.service,
                        _run_service=run, _safe_edit=AsyncMock(), logger=logging.getLogger(__name__),
                        secrets=secrets, io=io, KINDS=KINDS)
        exec(compile(ast.Module(body=[node], type_ignores=[]), "<long-delivery>", "exec"), self.env)
        self.events = RuntimeEvents()
        p = patch("runtime_safety.runtime_events", self.events)
        p.start()
        self.addCleanup(p.stop)

    async def run_job(self):
        await self.env["_run_confirmed_long"](self.update, key="private-key")

    async def test_resume_counts_only_new_sends(self):
        await self.run_job()
        self.assertEqual(self.message.reply_document.await_count, 2)
        self.assertIn("| video | delivery | ok | count=2", self.events.report())
        self.assertNotIn("private-", self.events.report())
        self.store.finish_long.assert_called_once()

    async def test_invalid_preflight_stops_all_sends(self):
        self.store.long_part.side_effect = lambda *args: None
        await self.run_job()
        self.message.reply_document.assert_not_awaited()
        self.assertIn("| video | output_validation | failed | long_output_invalid", self.events.report())

    async def test_acknowledgement_failure_stops_remaining_sends(self):
        self.store.mark_long_sent.return_value = False
        await self.run_job()
        self.message.reply_document.assert_awaited_once()
        self.store.finish_long.assert_not_called()
        self.assertIn("| video | delivery | failed | delivery_ack_failed | count=1", self.events.report())

    async def test_transport_failure_not_acknowledged(self):
        self.message.reply_document.side_effect = RuntimeError("private-fixture")
        await self.run_job()
        self.store.mark_long_sent.assert_not_called()
        report = self.events.report()
        self.assertIn("| video | delivery | failed | delivery_failed | count=0", report)
        self.assertNotIn("private-fixture", report)

    async def test_cancelled_send_preserves_propagation(self):
        self.message.reply_document.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await self.run_job()
        self.store.mark_long_sent.assert_not_called()
        self.registry.remove.assert_called_once()
        self.assertIn("| video | delivery | cancelled | delivery_cancelled | count=0", self.events.report())

    async def test_finalization_failure_does_not_resend_confirmed_parts(self):
        self.store.long_part.side_effect = lambda *args: (b"fixture", True)
        self.store.finish_long.return_value = False
        await self.run_job()
        self.message.reply_document.assert_not_awaited()
        self.assertIn("| video | delivery | failed | delivery_finalize_failed | count=0", self.events.report())

    async def test_disabled_path_has_no_events_or_work(self):
        self.env["long_video_enabled"] = lambda: False
        await self.run_job()
        self.store.read_long.assert_not_called()
        self.message.reply_document.assert_not_awaited()
        self.assertIn("Events retained: 0", self.events.report())
