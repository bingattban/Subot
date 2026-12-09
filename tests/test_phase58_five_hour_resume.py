"""Five-hour logical recovery integration with real checkpoint files/SQLite.

Models, audio extraction and Telegram are simulated; no production media,
credentials, remote GPU, or five-hour wall-clock workload is used.
"""
import ast
from contextvars import ContextVar
import hashlib
import io
from itertools import islice
import os
from pathlib import Path
import re
import tempfile
from types import SimpleNamespace as NS
from typing import Dict, List, Tuple
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, Mock, patch

from long_audio import LongAudio, ChunkFallbackError
from resume_store import ResumeStore, FORMATS, digest
from subtitle_quality import context_groups, timing_parts, usable_translation
from personal_glossary import PersonalGlossary
from zero_gpu import CHUNK_SECONDS, GPUCooldownActive

ROOT = Path(__file__).resolve().parents[1]
DURATION = 5 * 3600
COUNT = DURATION // CHUNK_SECONDS
URL = "https://example.invalid/fixture"


def stamp(seconds):
    ms = round(seconds*1000)
    h, ms = divmod(ms,3600000)
    m, ms = divmod(ms,60000)
    s, ms = divmod(ms,1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def cue(index):
    start = index*CHUNK_SECONDS + .1
    return f"{stamp(start)} --> {stamp(start+.4)}"


def transcript():
    return "\n\n".join(f"{i+1}\n{cue(i)}\nSynthetic phrase {i}." for i in range(COUNT))+"\n"


class FiveHourHybridResumeTests(TestCase):
    def test_interrupted_gpu_and_cpu_resume_only_remaining_intervals(self):
        self.assertEqual(COUNT,300)
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            source=root/"fixture.audio"
            source.write_bytes(b"synthetic stable audio identity")
            completed=123
            fallback_at={5,90}
            current={"index":None}
            def extraction(source,target,start,length):
                current["index"]=start//(CHUNK_SECONDS*1000)
                self.assertEqual(length,CHUNK_SECONDS*1000)
                return length
            def result(index):
                return iter([NS(start=.1,end=.5,text=f"Synthetic phrase {index}.")]),NS(language="en")
            def first_gpu(*args,**kwargs):
                i=current["index"]
                if i==completed or i in fallback_at:
                    raise GPUCooldownActive("synthetic cooldown")
                return result(i)
            def first_cpu(*args,**kwargs):
                i=current["index"]
                if i==completed:
                    raise RuntimeError("synthetic interruption")
                return result(i)
            gpu,cpu=Mock(),Mock()
            gpu.transcribe.side_effect=first_gpu
            cpu.transcribe.side_effect=first_cpu
            factory=Mock(return_value=cpu)
            def run(engine,progress=None):
                return engine.transcribe(gpu,source,DURATION,"gpu-fixture",{"beam_size":5},
                    lambda lang:lang,stamp,progress,fallback_factory=factory,
                    fallback_profile="cpu-fixture",fallback_options={"beam_size":5,"vad_filter":True})
            checkpoints=root/"checkpoints"
            with patch("long_audio.extract_chunk",side_effect=extraction) as extract:
                with self.assertRaises(ChunkFallbackError):
                    run(LongAudio(checkpoints,chunk_seconds=CHUNK_SECONDS))
                self.assertEqual(extract.call_count,completed+1)
                self.assertEqual(cpu.transcribe.call_count,len(fallback_at)+1)
                self.assertEqual(len(list(checkpoints.rglob("*.json"))),completed)
                extract.reset_mock()
                gpu.reset_mock()
                cpu.reset_mock()
                factory.reset_mock()
                gpu.transcribe.side_effect=lambda *a,**k:result(current["index"])
                progress=Mock()
                resumed=run(LongAudio(checkpoints,chunk_seconds=CHUNK_SECONDS),progress)
                self.assertEqual(resumed,(transcript(),"en",DURATION,True))
                self.assertEqual(extract.call_count,COUNT-completed)
                self.assertEqual(gpu.transcribe.call_count,COUNT-completed)
                cpu.transcribe.assert_not_called()
                factory.assert_not_called()
                progress.assert_called_with(DURATION,DURATION)
                self.assertEqual(len(list(checkpoints.rglob("*.json"))),COUNT)
                extract.reset_mock()
                gpu.reset_mock()
                self.assertEqual(run(LongAudio(checkpoints,chunk_seconds=CHUNK_SECONDS)),resumed)
                extract.assert_not_called()
                gpu.transcribe.assert_not_called()


def service_harness():
    tree=ast.parse((ROOT/"subtitle_service.py").read_text(encoding="utf-8"))
    service=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=="SubtitleService")
    names={"_translate_subtitle_content_impl","_parse_srt_blocks","_normalize_srt",
           "_generate_output_formats","_convert_srt_to_vtt","_extract_text_only"}
    nodes=[n for n in service.body if isinstance(n,ast.FunctionDef) and n.name in names]
    if {n.name for n in nodes}!=names:
        raise AssertionError("Missing production methods")
    env={"ProgressCallback":object,"Dict":Dict,"List":List,"Tuple":Tuple,
         "hashlib":hashlib,"islice":islice,"digest":digest,"re":re,"os":os,"Path":Path,
         "timing_parts":timing_parts,"context_groups":context_groups,
         "usable_translation":usable_translation,
         "_TRANSLATION_SOURCES":ContextVar("fixture_sources",default=set()),"_used_source":Mock()}
    cls=ast.ClassDef(name="Harness",bases=[],keywords=[],body=nodes,decorator_list=[])
    exec(compile(ast.fix_missing_locations(ast.Module(body=[cls],type_ignores=[])),
                 "<production-translation-methods>","exec"),env)
    return env["Harness"]()


class FiveHourTranslationDeliveryTests(IsolatedAsyncioTestCase):
    async def test_interrupted_translation_then_delivery_reopens_real_sqlite(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            db=root/"resume.sqlite3"
            owner="fixture-chat:fixture-user"
            source=transcript()
            def prepare():
                service=service_harness()
                service.resume_store=ResumeStore(db)
                service._normalize_lang=lambda lang:lang
                service.context_translation=True
                # Match the real service's glossary configuration without
                # loading any private owner data into the integration test.
                service.personal_glossary=PersonalGlossary(root/"empty-personal-glossary.json")
                service.use_glossary=False
                service.opus_batch_size=16
                service._opus_fallback=False
                service._cache_key=lambda *args:digest(args)
                service._emit_progress=Mock()
                service._new_temp_dir=lambda _:root
                return service
            def translate(texts,lang):
                self.assertEqual(lang,"en")
                return ["عبارة تجريبية "+text.split()[-1] for text in texts]
            first=prepare()
            key=first.resume_store.begin(owner,URL)
            self.assertIsNotNone(key)
            complete_batches=7
            first._translate_batch_fast=Mock(side_effect=[
                translate([f"Synthetic phrase {j}." for j in range(i*16,(i+1)*16)],"en")
                for i in range(complete_batches)]+[RuntimeError("synthetic translation interruption")])
            with self.assertRaisesRegex(RuntimeError,"synthetic translation interruption"):
                first._translate_subtitle_content_impl(source,"en")
            self.assertEqual(first._translate_batch_fast.call_count,8)

            service=prepare()
            self.assertEqual(service.resume_store.latest(owner),URL)
            service._translate_batch_fast=Mock(side_effect=translate)
            arabic=service._translate_subtitle_content_impl(source,"en")
            remaining=COUNT-complete_batches*16
            self.assertEqual(service._translate_batch_fast.call_count,(remaining+15)//16)
            processed=[text for call in service._translate_batch_fast.call_args_list for text in call.args[0]]
            self.assertEqual(processed,[f"Synthetic phrase {i}." for i in range(complete_batches*16,COUNT)])
            blocks=service._parse_srt_blocks(arabic)
            self.assertEqual(len(blocks),COUNT)
            self.assertEqual(blocks,[(cue(i),[f"عبارة تجريبية {i}."]) for i in range(COUNT)])
            outputs=service._generate_output_formats(arabic)
            self.assertEqual(set(outputs),set(FORMATS))
            self.assertTrue(Path(outputs["vtt"]).read_text(encoding="utf-8").startswith("WEBVTT"))
            self.assertEqual(len(Path(outputs["txt"]).read_text(encoding="utf-8").splitlines()),COUNT)

            # Use actual send helpers with a real durable outbox and simulated
            # Telegram responses. A failed VTT send must not acknowledge VTT.
            tree=ast.parse((ROOT/"handlers.py").read_text(encoding="utf-8"))
            nodes=[n for n in tree.body if isinstance(n,ast.AsyncFunctionDef)
                   and n.name in {"_send_outputs","_send_saved_outputs"}]
            async def run(fn,*args,**kwargs):
                return fn(*args,**kwargs)
            env={"Update":object,"_run_service":run,"subtitle_service":service,"io":io,"os":os}
            exec(compile(ast.Module(body=nodes,type_ignores=[]),"<production-delivery>","exec"),env)
            sent=[]
            async def send_fail_vtt(**kwargs):
                if kwargs["filename"].endswith(".vtt"):
                    raise RuntimeError("synthetic delivery interruption")
                sent.append(kwargs["filename"])
            update=NS(message=NS(reply_document=AsyncMock(side_effect=send_fail_vtt)))
            with self.assertRaisesRegex(RuntimeError,"synthetic delivery interruption"):
                await env["_send_outputs"](update,outputs,"fixture","Arabic",key)
            self.assertEqual(sent,["fixture.srt"])

            reopened=prepare()
            snapshot=reopened.resume_store.read_outputs(key)
            self.assertIsNotNone(snapshot)
            self.assertEqual(snapshot[3],1)
            self.assertEqual(snapshot[2],{kind:Path(outputs[kind]).read_bytes() for kind in FORMATS})
            self.assertIsNone(reopened.resume_store.latest("other-owner"))
            env["subtitle_service"]=reopened
            async def send_ok(**kwargs):
                self.assertEqual(kwargs["document"].read(),snapshot[2][kwargs["filename"].rsplit(".",1)[1]])
                sent.append(kwargs["filename"])
            update.message.reply_document=AsyncMock(side_effect=send_ok)
            await env["_send_saved_outputs"](update,key,snapshot)
            self.assertEqual(sent,["fixture.srt","fixture.vtt","fixture.txt"])
            self.assertIsNone(reopened.resume_store.latest(owner))
            self.assertIsNone(reopened.resume_store.read_outputs(key))
            reopened._translate_batch_fast=Mock(side_effect=AssertionError("already translated"))
            self.assertEqual(reopened._translate_subtitle_content_impl(source,"en"),arabic)
            reopened._translate_batch_fast.assert_not_called()
