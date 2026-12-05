"""Chunk-local recovery keeps good GPU work and separates CPU checkpoints."""
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import TestCase
from unittest.mock import Mock, patch
from long_audio import LongAudio, ChunkFallbackError
from video_duration import VideoDurationError

def result(text, language="en"):
    return iter([NS(start=0.1,end=0.5,text=text)]),NS(language=language)

class ChunkRecoveryTests(TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.source=self.root/"audio.bin"
        self.source.write_bytes(b"synthetic audio")
        self.audio=LongAudio(self.root/"checkpoints",chunk_seconds=1)
        self.gpu=Mock()
        self.cpu=Mock()
        self.factory=Mock(return_value=self.cpu)
        self.extract=patch("long_audio.extract_chunk",side_effect=lambda *a:a[-1]).start()
        self.addCleanup(patch.stopall)

    def run_audio(self, profile="cpu-profile"):
        return self.audio.transcribe(self.gpu,self.source,3,"gpu-profile",{"beam_size":5},
            lambda x:x,lambda x:f"{x:.3f}",fallback_factory=self.factory,
            fallback_profile=profile,fallback_options={"beam_size":5,"vad_filter":True})

    def test_recover_only_failed_chunk_and_resume_gpu(self):
        self.gpu.transcribe.side_effect=[result("first"),RuntimeError("GPU unavailable"),result("third")]
        self.cpu.transcribe.return_value=result("middle")
        content, lang, duration, mixed=self.run_audio()
        self.assertTrue(mixed)
        self.assertEqual((lang,duration),("en",3))
        self.assertEqual(self.gpu.transcribe.call_count,3)
        self.cpu.transcribe.assert_called_once()
        self.factory.assert_called_once()
        self.assertIn("1.100 --> 1.500",content)
        self.assertLess(content.index("first"),content.index("middle"))
        self.assertLess(content.index("middle"),content.index("third"))
        self.assertEqual(self.cpu.transcribe.call_args.kwargs["language"],"en")
        self.assertTrue(self.cpu.transcribe.call_args.kwargs["vad_filter"])

    def test_resume_uses_both_checkpoint_types_without_decoding(self):
        self.gpu.transcribe.side_effect=[result("first"),RuntimeError(),result("third")]
        self.cpu.transcribe.return_value=result("middle")
        first=self.run_audio()
        self.gpu.reset_mock()
        self.cpu.reset_mock()
        self.factory.reset_mock()
        self.extract.reset_mock()
        self.assertEqual(self.run_audio(),first)
        self.gpu.transcribe.assert_not_called()
        self.cpu.transcribe.assert_not_called()
        self.factory.assert_not_called()
        self.extract.assert_not_called()

    def test_changed_cpu_profile_retries_only_cpu_interval(self):
        self.gpu.transcribe.side_effect=[result("first"),RuntimeError(),result("third")]
        self.cpu.transcribe.return_value=result("middle")
        self.run_audio()
        self.gpu.reset_mock()
        self.gpu.transcribe.side_effect=[result("new middle")]
        self.cpu.reset_mock()
        output=self.run_audio("different-cpu")
        self.assertFalse(output[-1])
        self.assertIn("new middle",output[0])
        self.gpu.transcribe.assert_called_once()
        self.cpu.transcribe.assert_not_called()

    def test_both_fail_then_resume_retains_completed_primary_chunk(self):
        self.gpu.transcribe.side_effect=[result("first"),RuntimeError()]
        self.cpu.transcribe.side_effect=RuntimeError()
        with self.assertRaises(ChunkFallbackError):
            self.run_audio()
        self.gpu.reset_mock()
        self.gpu.transcribe.side_effect=[result("middle"),result("third")]
        self.cpu.reset_mock()
        output=self.run_audio()
        self.assertFalse(output[-1])
        self.assertIn("first",output[0])
        self.assertEqual(self.gpu.transcribe.call_count,2)
        self.cpu.transcribe.assert_not_called()

    def test_all_gpu_does_not_load_cpu(self):
        self.gpu.transcribe.side_effect=[result("first"),result("middle"),result("third")]
        self.assertFalse(self.run_audio()[-1])
        self.factory.assert_not_called()

    def test_duration_error_never_triggers_fallback(self):
        self.gpu.transcribe.side_effect=VideoDurationError("bad duration")
        with self.assertRaises(VideoDurationError):
            self.run_audio()
        self.factory.assert_not_called()
