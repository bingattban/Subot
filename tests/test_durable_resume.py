"""Durable delivery and five-hour chunk-resume regression tests."""
import ast
import asyncio
import json
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import TestCase, IsolatedAsyncioTestCase
from unittest.mock import Mock, AsyncMock, patch

from resume_store import ResumeStore, FORMATS
from long_audio import LongAudio, MAX_CHECKPOINT_BYTES
from video_duration import VideoDurationError

ROOT=Path(__file__).resolve().parents[1]


class ResumeStoreTests(TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.path=self.root/"resume.sqlite3"
        self.store=ResumeStore(self.path)
        self.key=self.store.begin("1:1","https://example.invalid/video")
        self.files={}
        for kind in FORMATS:
            p=self.root/("output."+kind)
            p.write_bytes(("synthetic "+kind).encode())
            self.files[kind]=str(p)

    def save(self):
        return self.store.save_outputs(self.key,self.files,"movie","Arabic")

    def test_reopen_preserves_sent_bits(self):
        self.assertTrue(self.save())
        self.assertTrue(self.store.mark_sent(self.key,"srt"))
        reopened=ResumeStore(self.path)
        self.assertEqual(reopened.read_outputs(self.key)[3],1)
        self.assertFalse(reopened.finish_delivery(self.key))
        self.assertTrue(reopened.mark_sent(self.key,"vtt"))
        self.assertTrue(reopened.mark_sent(self.key,"txt"))
        self.assertTrue(reopened.finish_delivery(self.key))
        self.assertIsNone(reopened.latest("1:1"))

    def test_resaving_same_bytes_never_resets_mask(self):
        self.assertTrue(self.save())
        self.assertTrue(self.store.mark_sent(self.key,"srt"))
        self.assertTrue(self.save())
        self.assertEqual(self.store.read_outputs(self.key)[3],1)

    def test_changed_output_does_not_replace_partial_delivery(self):
        self.assertTrue(self.save())
        self.assertTrue(self.store.mark_sent(self.key,"srt"))
        Path(self.files["srt"]).write_bytes(b"changed")
        self.assertFalse(self.save())
        self.assertEqual(self.store.read_outputs(self.key)[2]["srt"],b"synthetic srt")

    def test_disabled_store_safe(self):
        s=ResumeStore(None)
        self.assertIsNone(s.begin("1:1","url"))
        self.assertIsNone(s.read_batch("key",1))
        self.assertFalse(s.save_outputs("key",self.files,"movie","caption"))
        self.assertFalse(s.mark_sent("key","srt"))
        self.assertFalse(s.finish_delivery("key"))
        s.purge()

    def test_missing_job_or_unsaved_output_not_acknowledged(self):
        self.assertFalse(self.store.mark_sent(self.key,"srt"))
        self.assertFalse(self.store.mark_sent("missing","srt"))
        self.assertFalse(self.store.finish_delivery(self.key))

    def test_owner_isolation(self):
        other=self.store.begin("2:2","https://example.invalid/video")
        self.assertNotEqual(other,self.key)
        self.assertTrue(self.save())
        self.assertIsNone(self.store.read_outputs(other))

    def test_translation_batch_survives_reopen(self):
        self.store.save_batch("batch",["مرحبا"])
        self.assertEqual(ResumeStore(self.path).read_batch("batch",1),["مرحبا"])
        self.assertIsNone(self.store.read_batch("batch",2))


class LongAudioTests(TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.source=self.root/"synthetic.audio"
        self.source.write_bytes(b"synthetic audio identity")
        self.checkpoints=self.root/"checkpoints"

    def run_audio(self,engine,model,duration=18000,progress=None):
        return engine.transcribe(model,self.source,duration,"cpu-profile",
                                 {"beam_size":5,"vad_filter":True},lambda s:s,
                                 lambda s:f"{s:.3f}",progress)

    @staticmethod
    def result():
        return [NS(start=0,end=1,text="original")],NS(language="en")

    @patch("long_audio.extract_chunk",side_effect=lambda source,target,start,length:length)
    def test_five_hour_resume_skips_completed_chunks(self,extract):
        model=Mock()
        model.transcribe.side_effect=[self.result()]*7+[RuntimeError("interruption")]
        with self.assertRaises(RuntimeError):
            self.run_audio(LongAudio(self.checkpoints),model)
        self.assertEqual(model.transcribe.call_count,8)
        reopened=LongAudio(self.checkpoints)
        model=Mock()
        model.transcribe.side_effect=lambda *a,**kw:self.result()
        progress=Mock()
        content,lang,duration,fallback=self.run_audio(reopened,model,progress=progress)
        self.assertEqual(model.transcribe.call_count,13)
        self.assertEqual(content.count("original"),20)
        self.assertIn("17100.000 --> 17101.000",content)
        self.assertEqual((lang,duration,fallback),("en",18000,False))
        progress.assert_called_with(18000,18000)
        model.transcribe.reset_mock()
        self.assertEqual(self.run_audio(reopened,model)[0],content)
        model.transcribe.assert_not_called()

    @patch("long_audio.extract_chunk",side_effect=lambda source,target,start,length:length)
    def test_corrupt_checkpoint_recomputed_only(self,extract):
        model=Mock()
        model.transcribe.side_effect=lambda *a,**kw:self.result()
        engine=LongAudio(self.checkpoints)
        self.run_audio(engine,model,1800)
        path=next(self.checkpoints.glob("*/00000000.json"))
        payload=json.loads(path.read_text())
        self.assertIn("checksum",payload)
        payload["cues"][0][2]="tampered"
        path.write_text(json.dumps(payload))
        model.transcribe.reset_mock()
        content,*_=self.run_audio(engine,model,1800)
        self.assertEqual(model.transcribe.call_count,1)
        self.assertNotIn("tampered",content)

    @patch("long_audio.extract_chunk")
    def test_over_five_hours_rejected_before_decoder(self,extract):
        model=Mock()
        with self.assertRaises(VideoDurationError):
            self.run_audio(LongAudio(self.checkpoints),model,18000.1)
        extract.assert_not_called()
        model.transcribe.assert_not_called()

    def test_oversized_checkpoint_ignored(self):
        path=self.root/"oversize.json"
        path.write_bytes(b"x"*(MAX_CHECKPOINT_BYTES+1))
        self.assertIsNone(LongAudio(self.checkpoints)._read(path,0,1000,None))


class DeliveryTests(IsolatedAsyncioTestCase):
    def setUp(self):
        import io
        tree=ast.parse((ROOT/"handlers.py").read_text())
        names={"_send_outputs","_send_saved_outputs"}
        nodes=[n for n in tree.body if isinstance(n,ast.AsyncFunctionDef) and n.name in names]
        self.store=Mock()
        self.store.mark_sent.return_value=True
        self.store.finish_delivery.return_value=True
        async def run(fn,*a,**kw):
            return fn(*a,**kw)
        import os
        self.env={"Update":object,"_run_service":run,
                  "subtitle_service":NS(resume_store=self.store),"io":io,"os":os}
        exec(compile(ast.Module(body=nodes,type_ignores=[]),"<delivery>","exec"),self.env)
        self.update=NS(message=NS(reply_document=AsyncMock()))
        self.snapshot=("movie","Arabic",{f:f.encode() for f in FORMATS},1)

    async def test_only_unsent_formats(self):
        await self.env["_send_saved_outputs"](self.update,"key",self.snapshot)
        self.assertEqual([c.kwargs["filename"] for c in self.update.message.reply_document.call_args_list],
                         ["movie.vtt","movie.txt"])
        self.store.finish_delivery.assert_called_once_with("key")

    async def test_failed_ack_stops_remaining_sends(self):
        self.store.mark_sent.return_value=False
        with self.assertRaises(RuntimeError):
            await self.env["_send_saved_outputs"](self.update,"key",self.snapshot)
        self.update.message.reply_document.assert_awaited_once()
        self.store.finish_delivery.assert_not_called()

    async def test_failed_send_not_acknowledged(self):
        self.update.message.reply_document.side_effect=RuntimeError("network")
        with self.assertRaises(RuntimeError):
            await self.env["_send_saved_outputs"](self.update,"key",self.snapshot)
        self.store.mark_sent.assert_not_called()
        self.store.finish_delivery.assert_not_called()

    async def test_failed_outbox_save_not_bypassed(self):
        self.store.save_outputs.return_value=False
        with self.assertRaises(RuntimeError):
            await self.env["_send_outputs"](self.update,{},"movie","Arabic","key")
        self.update.message.reply_document.assert_not_awaited()

    async def test_complete_mask_retries_finalization_without_sends(self):
        self.store.finish_delivery.return_value=False
        with self.assertRaises(RuntimeError):
            await self.env["_send_saved_outputs"](self.update,"key",(*self.snapshot[:3],7))
        self.update.message.reply_document.assert_not_awaited()
        self.store.finish_delivery.assert_called_once_with("key")
