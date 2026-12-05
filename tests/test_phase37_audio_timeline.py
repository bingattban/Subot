"""Production extraction regression with actual FFmpeg, no models or network."""
import ast
import logging
import shutil
import subprocess
import tempfile
import wave
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import TestCase
from unittest.mock import Mock,patch
from long_audio import LongAudio,AudioChunkDurationError,extract_chunk,normalize_chunk_source,chunk_cues,ChunkTimingError
from video_duration import VideoDurationError
from runtime_safety import configure_logging

class RealAudioTests(TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        self.source=self.root/"source.wav"
        with wave.open(str(self.source),"wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(b"\0\0"*48000)

    def test_extract_reports_mismatch_without_padding(self):
        target=self.root/"chunk.wav"
        with self.assertRaises(AudioChunkDurationError):
            extract_chunk(self.source,target,0,4000)
        with wave.open(str(target),"rb") as w:
            self.assertEqual(w.getnframes(),48000)

    def test_normalized_retry_uses_actual_sample_length_and_resumes(self):
        # Container-reported duration exceeds the decoded stream by 1s.
        # The first extraction fails. Normalization uses real samples.
        model=Mock()
        model.transcribe.side_effect=lambda *a,**k:(
            iter([NS(start=.1,end=.5,text="fixture words")]),NS(language="en"))
        audio=LongAudio(self.root/"checkpoints",chunk_seconds=5)
        def run():
            return audio.transcribe(model,self.source,4,"profile",{},lambda x:x,lambda x:f"{x:.3f}")
        first=run()
        self.assertEqual(first[1:],("en",3.0,True))
        self.assertIn("fixture words",first[0])
        model.transcribe.assert_called_once()
        model.reset_mock()
        self.assertEqual(run(),first)
        model.transcribe.assert_not_called()
        self.assertFalse(list(self.root.glob("asr-normalized-*")))
        self.assertTrue(self.source.exists())

    def test_large_duration_difference_rejected(self):
        with self.assertRaises(VideoDurationError):
            normalize_chunk_source(self.source,self.root/"normalized.wav",8)

    def test_no_space_rejected_before_decode(self):
        with patch("long_audio.shutil.disk_usage",return_value=NS(free=1)):
            with patch("long_audio.subprocess.run") as ff:
                with self.assertRaises(VideoDurationError):
                    normalize_chunk_source(self.source,self.root/"normalized.wav",3)
                ff.assert_not_called()

    def test_decode_failure_not_retried_as_duration_mismatch(self):
        model=Mock()
        model.transcribe.side_effect=RuntimeError("decoder unavailable")
        audio=LongAudio(self.root/"checkpoints",chunk_seconds=5)
        with patch("long_audio.normalize_chunk_source") as normal:
            with self.assertRaises(RuntimeError):
                audio.transcribe(model,self.source,3,"profile",{},lambda x:x,str)
            normal.assert_not_called()

    def test_observed_tail_drift_clamped_without_dropping_text(self):
        for start,end in ((59.06,61.06),(58.17,61.89),(59.77,61.77)):
            self.assertEqual(chunk_cues([NS(start=start,end=end,text="fixture")],60000,60000),
                [[round(start*1000),60000,"fixture"]])
        for start,end in ((57,61.88),(58.17,62.1),(60,61)):
            with self.assertRaises(ChunkTimingError):
                chunk_cues([NS(start=start,end=end,text="fixture")],60000,60000)
        with self.assertRaises(ChunkTimingError):
            chunk_cues([NS(start=58.17,end=61.89,text="first"),NS(start=59,end=60,text="last")],60000,60000)

    def test_probe_alias_shares_owner_guard(self):
        tree=ast.parse((Path(__file__).resolve().parents[1]/"app.py").read_text(encoding="utf-8"))
        handlers=[n for n in ast.walk(tree) if isinstance(n,ast.Call) and isinstance(n.func,ast.Name)
                  and n.func.id=="CommandHandler" and n.args and isinstance(n.args[0],ast.List)]
        found=[n for n in handlers if ast.literal_eval(n.args[0])==["testproviders","testprovides"]]
        self.assertEqual(len(found),1)
        self.assertEqual(found[0].args[1].func.id,"owner_only")

    def test_argos_info_logging_is_suppressed(self):
        names=("argostranslate","argostranslate.utils")
        old={n:logging.getLogger(n).level for n in names}
        try:
            configure_logging(logging.INFO)
            self.assertTrue(all(logging.getLogger(n).getEffectiveLevel()>=logging.WARNING for n in names))
        finally:
            for n,level in old.items():
                logging.getLogger(n).setLevel(level)
