"""A memory failure must not repeat at every remaining audio interval."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
from unittest import TestCase
from unittest.mock import Mock, patch
import wave

from asr_metrics import ASRMetrics
from long_audio import BatchedChunkDecoder, LongAudio


def result(text):
    return iter([NS(start=.1, end=.5, text=text)]), NS(language="en")


def lazy_memory_failure():
    yield NS(start=.1, end=.2, text="uncommitted partial")
    raise MemoryError("synthetic memory exhaustion")


class BatchMemoryTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / "audio.wav"
        with wave.open(str(self.source), "wb") as writer:
            writer.setnchannels(1)
            writer.setsampwidth(2)
            writer.setframerate(16000)
            writer.writeframes(bytes(4 * 16000 * 2))
        self.audio = LongAudio(self.root / "checkpoints", chunk_seconds=1)
        self.pipeline = Mock()
        self.factory = Mock(return_value=self.pipeline)
        self.cpu = Mock()
        self.cpu.transcribe.side_effect = lambda *a, **k: result("contextual")
        self.cpu_factory = Mock(return_value=self.cpu)
        self.decoder = BatchedChunkDecoder(self.cpu, 4, factory=self.factory)
        self.metrics = ASRMetrics()

    def run_audio(self, decoder=None, profile="batch-profile", recovery=True):
        kwargs = dict(fallback_factory=self.cpu_factory,
                      fallback_profile="contextual-profile",
                      fallback_options={"beam_size":5,"vad_filter":True}) if recovery else {}
        with patch("long_audio.asr_metrics", self.metrics):
            return self.audio.transcribe(
                decoder or self.decoder, self.source, 4, profile,
                {"beam_size":5,"vad_filter":True}, lambda code:code,
                lambda seconds:f"{seconds:.3f}", **kwargs)

    def test_lazy_failure_skips_only_unfinished_batches_and_resumes_checkpoints(self):
        self.pipeline.transcribe.side_effect = [
            result("first"),
            (lazy_memory_failure(), NS(language="en")),
        ]
        first = self.run_audio()
        self.assertTrue(first[-1])
        self.assertIn("first", first[0])
        self.assertNotIn("uncommitted partial", first[0])
        self.assertEqual(first[0].count("contextual"), 3)
        self.assertEqual(self.pipeline.transcribe.call_count, 2)
        self.assertEqual(self.cpu.transcribe.call_count, 3)
        self.cpu_factory.assert_called_once()
        snapshot = self.metrics.snapshot()
        self.assertEqual(snapshot["batched_ok"][0], 1)
        self.assertEqual(snapshot["batched_failed"][0], 1)
        self.assertEqual(snapshot["batched_memory_skip"][0], 2)
        self.assertEqual(snapshot["cpu_ok"][0], 3)
        self.assertIn("تجاوز الدفعي بعد نفاد الذاكرة: 2", "\n".join(self.metrics.render()))
        fresh = BatchedChunkDecoder(self.cpu, 4, factory=self.factory)
        self.assertEqual(self.run_audio(decoder=fresh), first)
        self.assertEqual(self.pipeline.transcribe.call_count, 2)
        self.assertEqual(self.cpu.transcribe.call_count, 3)

    def test_explicit_runtime_memory_failure_is_job_local(self):
        self.pipeline.transcribe.side_effect = RuntimeError("CPU out of memory")
        output = self.run_audio()
        self.assertTrue(output[-1])
        self.pipeline.transcribe.assert_called_once()
        self.assertEqual(self.metrics.snapshot()["batched_memory_skip"][0],3)
        # A new decoder instance can use the same shared CPU model.
        self.pipeline.transcribe.side_effect = lambda *a, **k: result("batch")
        fresh = BatchedChunkDecoder(self.cpu, 4, factory=self.factory)
        self.assertFalse(self.run_audio(decoder=fresh, profile="another-job")[-1])
        self.assertEqual(self.pipeline.transcribe.call_count,5)

    def test_non_memory_failure_does_not_suspend_batching(self):
        self.pipeline.transcribe.side_effect = [
            result("first"), RuntimeError("ordinary decoder failure"),
            result("third"), result("fourth"),
        ]
        self.assertTrue(self.run_audio()[-1])
        self.assertEqual(self.pipeline.transcribe.call_count,4)
        self.cpu.transcribe.assert_called_once()
        self.assertEqual(self.metrics.snapshot()["batched_memory_skip"][0],0)

    def test_without_recovery_memory_failure_is_not_swallowed(self):
        self.pipeline.transcribe.side_effect = MemoryError()
        with self.assertRaises(MemoryError):
            self.run_audio(recovery=False)
        self.cpu_factory.assert_not_called()
        self.assertEqual(self.metrics.snapshot()["batched_memory_skip"][0],0)
