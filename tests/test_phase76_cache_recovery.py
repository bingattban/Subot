"""Exercise real cache service methods with local files and injected I/O failures."""
import ast
import hashlib
import logging
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from threading import RLock
import time
from types import SimpleNamespace as NS
from unittest import TestCase
from unittest.mock import patch

from subtitle_quality import TRANSLATION_VALIDATION_REVISION

ROOT = Path(__file__).resolve().parents[1]


def service_harness(root):
    tree = ast.parse((ROOT / "subtitle_service.py").read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "SubtitleService")
    names = {"_cache_key", "_cache_valid", "_snapshot_cache", "_publish_cache",
             "_get_cached_outputs", "_store_cached_outputs", "_get_cached_file",
             "_store_cached_file"}
    nodes = [n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name in names]
    assert {n.name for n in nodes} == names
    env = dict(Path=Path, os=os, shutil=shutil, time=time, hashlib=hashlib,
               logger=logging.getLogger(__name__),
               TRANSLATION_VALIDATION_REVISION=TRANSLATION_VALIDATION_REVISION)
    harness = ast.ClassDef(name="Harness", bases=[], keywords=[], body=nodes, decorator_list=[])
    exec(compile(ast.fix_missing_locations(ast.Module(body=[harness], type_ignores=[])),
                 "<production-cache>", "exec"), env)
    s = env["Harness"]()
    s._cache_lock = RLock()
    s.cache_dir = root / "cache"
    s.cache_dir.mkdir()
    s.cache_ttl = 10800
    s._opus_fallback = False
    def temp(prefix):
        path = root / (prefix + "_" + os.urandom(6).hex())
        path.mkdir()
        return path
    s._new_temp_dir = temp
    return s


class CacheRecoveryTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.s = service_harness(self.root)
        self.key = "a" * 64
        self.outputs = self.files("original")
        self.new = self.files("replacement")

    def files(self, label):
        folder = self.root / label
        folder.mkdir()
        outputs = {}
        for kind in ("srt", "vtt", "txt"):
            path = folder / ("result." + kind)
            path.write_text(label + " " + kind, encoding="utf-8")
            outputs[kind] = str(path)
        return outputs

    def assert_snapshot(self, expected):
        hit = self.s._get_cached_outputs(self.key)
        self.assertIsNotNone(hit)
        for kind in expected:
            self.assertEqual(Path(hit[kind]).read_bytes(), Path(expected[kind]).read_bytes())

    def test_successful_replacement_and_snapshot_survive_cache_cleanup(self):
        self.assertEqual(self.s._store_cached_outputs(self.key,self.outputs),self.outputs)
        self.assert_snapshot(self.outputs)
        self.s._store_cached_outputs(self.key,self.new)
        self.assert_snapshot(self.new)
        hit = self.s._get_cached_outputs(self.key)
        shutil.rmtree(self.s.cache_dir / self.key)
        for kind in self.new:
            self.assertEqual(Path(hit[kind]).read_bytes(),Path(self.new[kind]).read_bytes())

    def test_copy_failure_keeps_previous_complete_entry_and_job_outputs(self):
        self.s._store_cached_outputs(self.key,self.outputs)
        real_copy = shutil.copy2
        def copy(source,destination):
            if str(source).endswith("result.vtt"):
                raise OSError("synthetic disk failure")
            return real_copy(source,destination)
        with patch("shutil.copy2",side_effect=copy):
            self.assertEqual(self.s._store_cached_outputs(self.key,self.new),self.new)
        self.assert_snapshot(self.outputs)
        self.assertEqual([p.name for p in self.s.cache_dir.iterdir()],[self.key])
        self.assertTrue(all(Path(p).is_file() for p in self.new.values()))

    def test_install_failure_restores_previous_entry(self):
        self.s._store_cached_outputs(self.key,self.outputs)
        real_rename = Path.rename
        def rename(source,target):
            if source.name.startswith("stage_"):
                raise OSError("synthetic install failure")
            return real_rename(source,target)
        with patch.object(Path,"rename",new=rename):
            self.assertEqual(self.s._store_cached_outputs(self.key,self.new),self.new)
        self.assert_snapshot(self.outputs)
        self.assertEqual([p.name for p in self.s.cache_dir.iterdir()],[self.key])

    def test_read_failure_removes_partial_snapshot_and_is_cache_miss(self):
        self.s._store_cached_outputs(self.key,self.outputs)
        real_copy = shutil.copy2
        def copy(source,destination):
            if Path(source).suffix == ".vtt":
                raise OSError("synthetic read failure")
            return real_copy(source,destination)
        with patch("shutil.copy2",side_effect=copy):
            self.assertIsNone(self.s._get_cached_outputs(self.key))
        self.assertEqual(list(self.root.glob("cache_hit_*")),[])
        self.assert_snapshot(self.outputs)

    def test_missing_cache_root_or_empty_source_does_not_break_delivery(self):
        shutil.rmtree(self.s.cache_dir)
        self.assertEqual(self.s._store_cached_outputs(self.key,self.outputs),self.outputs)
        self.assertIsNone(self.s._get_cached_outputs(self.key))
        self.s.cache_dir.mkdir()
        Path(self.new["txt"]).write_bytes(b"")
        self.assertEqual(self.s._store_cached_outputs(self.key,self.new),self.new)
        self.assertIsNone(self.s._get_cached_outputs(self.key))
        self.assertEqual(list(self.s.cache_dir.iterdir()),[])

    def test_output_cache_namespace_matches_context_revision(self):
        s = self.s
        s.nllb = NS(revision="off")
        s.opus = NS(revision="opus")
        s.subtitle_corpus = NS(revision="corpus")
        s.whisper_model_name = "small"
        s.whisper_beam = 5
        s.context_translation = True
        s.use_glossary = False
        s.personal_glossary = NS(revision="personal")
        s.glossary_revision = "general"
        s.hotwords = ""
        s.model_revision = "1"
        s.local_argos_revision = "none"
        s.argos_version = "1"
        fields = ("opus","corpus","small",5,True,False,"personal","general","",
                  "1","none","1",TRANSLATION_VALIDATION_REVISION,"whisper","fixture")
        def key(prefix):
            return hashlib.sha256("||".join(str(v) for v in (prefix,*fields)).encode()).hexdigest()
        self.assertEqual(s._cache_key("whisper","fixture"),key("subot-v11-context-boundaries"))
        self.assertNotEqual(s._cache_key("whisper","fixture"),key("subot-v10-pivot"))
