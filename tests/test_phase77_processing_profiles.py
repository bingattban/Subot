"""Offline checks for explicit startup ASR processing modes."""
import ast
import hashlib
import json
import os
from pathlib import Path
from importlib.metadata import PackageNotFoundError
from types import SimpleNamespace as NS
from unittest import TestCase
from unittest.mock import patch

from runtime_safety import processing_profile

ROOT = Path(__file__).resolve().parents[1]


def service_methods():
    tree = ast.parse((ROOT / "subtitle_service.py").read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "SubtitleService")
    init = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "__init__")
    assignments = [n for n in init.body if isinstance(n, ast.Assign)
                   and isinstance(n.value, ast.Call)
                   and isinstance(n.value.func, ast.Name)
                   and n.value.func.id == "processing_profile"]
    assert len(assignments) == 1
    names = {"_whisper_profile", "_transcript_key"}
    methods = [n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name in names]
    assert {n.name for n in methods} == names
    env = dict(hashlib=hashlib, json=json, version=lambda name:"fixture-version",
               PackageNotFoundError=PackageNotFoundError, GPU_PROFILE="fixture-gpu")
    exec(compile(ast.Module(body=methods, type_ignores=[]), "<profile-keys>", "exec"), env)
    setup = compile(ast.Module(body=assignments, type_ignores=[]), "<profile-init>", "exec")
    return setup, env


def configured(mode, beam=5, batch=4):
    setup, env = service_methods()
    s = NS(whisper_beam=beam, whisper_batch_size=batch, whisper_model_name="small",
           whisper_revision="1", hotwords="", context_translation=True,
           long_audio_enabled=True, long_audio=NS(chunk_seconds=900))
    with patch.dict(os.environ, {"SUBOT_PROCESSING_MODE":mode}, clear=True):
        exec(setup, {"self":s, "processing_profile":processing_profile})
    return s, env


class ProcessingProfileTests(TestCase):
    def test_default_preserves_configured_values(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(processing_profile(7,4),("standard",7,4))
            self.assertEqual(processing_profile(1,0),("standard",1,0))

    def test_fast_reduces_beam_without_enabling_batching(self):
        self.assertEqual(processing_profile(5,0,"fast"),("fast",2,0))
        self.assertEqual(processing_profile(1,4,"fast"),("fast",1,4))

    def test_quality_preserves_larger_beam_and_disables_batching(self):
        self.assertEqual(processing_profile(2,4,"quality"),("quality",5,0))
        self.assertEqual(processing_profile(8,4,"quality"),("quality",8,0))

    def test_invalid_mode_is_redacted_and_falls_back(self):
        value = "private-fixture-value"
        with self.assertLogs("runtime_safety",level="WARNING") as logs:
            self.assertEqual(processing_profile(5,4,value),("standard",5,4))
        self.assertNotIn(value," ".join(logs.output))

    def test_actual_service_initialization_and_batch_policy(self):
        fast, env = configured("fast")
        quality, _ = configured("quality")
        standard, _ = configured("standard")
        self.assertEqual((fast.processing_mode,fast.whisper_beam),("fast",2))
        self.assertEqual((quality.processing_mode,quality.whisper_beam),("quality",5))
        self.assertEqual((standard.processing_mode,standard.whisper_beam),("standard",5))
        batch = env["_whisper_profile"]
        for duration,expected in ((60,4),(900,0),(1800,4)):
            self.assertEqual(batch(fast,duration),expected)
            self.assertEqual(batch(standard,duration),expected)
            self.assertEqual(batch(quality,duration),0)
        self.assertTrue(quality.context_translation)
        self.assertEqual(quality.whisper_model_name,standard.whisper_model_name)
        # An environment change must not silently alter this initialized service.
        with patch.dict(os.environ,{"SUBOT_PROCESSING_MODE":"quality"}):
            self.assertEqual(fast.processing_mode,"fast")
            self.assertEqual(fast.whisper_beam,2)

    def test_decoder_keys_distinguish_effective_settings_not_mode_label(self):
        fast, env = configured("fast")
        quality, _ = configured("quality")
        standard, _ = configured("standard")
        equal, _ = configured("standard",beam=5,batch=0)
        meta={"extractor_key":"fixture","id":"movie","timestamp":1}
        def key(service,gpu=False,duration=1800):
            batch=env["_whisper_profile"](service,duration)
            return env["_transcript_key"](service,"https://example.com/fixture",
                                          meta,duration,batch,gpu=gpu)
        self.assertEqual(len({key(fast),key(quality),key(standard)}),3)
        self.assertEqual(key(quality),key(equal))
        self.assertNotEqual(key(quality,gpu=True),key(quality))
        self.assertNotEqual(key(fast,gpu=True),key(quality,gpu=True))
