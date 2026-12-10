"""Offline qualification of fixed ZeroGPU attempt outcomes."""
import tempfile
import wave
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch

from runtime_safety import RuntimeEvents
from zero_gpu import ZeroGPUClient, GPUChunkRejected, GPUCooldownActive


class GPUOutcomeTests(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.audio = self.root / "input.wav"
        with wave.open(str(self.audio), "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(16000)
            out.writeframes(b"\0\0" * 16000)
        self.events = RuntimeEvents()
        p = patch("zero_gpu.runtime_events", self.events)
        p.start()
        self.addCleanup(p.stop)
        self.clock = Mock(return_value=100.0)
        self.remote = Mock()
        self.factory = Mock(return_value=self.remote)
        self.client = ZeroGPUClient(self.root, "owner/space", "private-token",
                                    client_factory=self.factory, clock=self.clock)

    def test_success_and_invalid_result_are_distinct(self):
        self.remote.predict.return_value = {"segments": [[0, 0.5, "private text"]],
                                            "language": "en"}
        self.client.transcribe(self.audio)
        self.remote.predict.return_value = {"error": "invalid_result"}
        for _ in range(2):
            with self.assertRaises(GPUChunkRejected):
                self.client.transcribe(self.audio)
        with self.assertRaises(GPUCooldownActive):
            self.client.transcribe(self.audio)
        report = self.events.report()
        self.assertIn("gpu_request_ok | audio_seconds=1.000", report)
        self.assertEqual(report.count("gpu_result_rejected"), 2)
        self.assertIn("gpu_cooldown_skip", report)
        self.assertEqual(self.remote.predict.call_count, 3)
        self.assertEqual(self.client._retry_after, 130.0)
        self.assertNotIn("private text", report)
        self.assertNotIn("private-token", report)
        self.assertEqual(list(self.root.glob("*.wav")), [self.audio])

    def test_client_initialization_failure_and_cooldown(self):
        self.factory.side_effect = RuntimeError("private initialization")
        with self.assertRaises(RuntimeError):
            self.client.transcribe(self.audio)
        with self.assertRaises(GPUCooldownActive):
            self.client.transcribe(self.audio)
        report = self.events.report()
        self.assertIn("gpu_client_init_failed", report)
        self.assertIn("gpu_cooldown_skip", report)
        self.assertNotIn("private initialization", report)
        self.assertEqual(self.client._retry_after, 220.0)
        self.remote.predict.assert_not_called()
        self.assertEqual(list(self.root.glob("*.wav")), [self.audio])

    def test_remote_request_failure_preserves_recovery_policy(self):
        self.remote.predict.side_effect = TimeoutError("private request")
        with self.assertRaises(TimeoutError):
            self.client.transcribe(self.audio)
        self.assertIn("gpu_request_failed", self.events.report())
        self.assertNotIn("private request", self.events.report())
        self.assertEqual(self.client._retry_after, 220.0)
        self.assertIsNone(self.client._client)
        self.assertEqual(list(self.root.glob("*.wav")), [self.audio])

    def test_local_ticket_failure_does_not_call_remote(self):
        self.client.root = self.root / "missing"
        with self.assertRaises(FileNotFoundError):
            self.client.transcribe(self.audio)
        self.assertIn("gpu_ticket_failed", self.events.report())
        self.factory.assert_not_called()
        self.assertEqual(self.client._retry_after, 220.0)
