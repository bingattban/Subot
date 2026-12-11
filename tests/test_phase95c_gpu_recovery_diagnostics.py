"""Local ZeroGPU recovery diagnostics; no GPU or external network."""
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
import wave

from zero_gpu import ZeroGPUClient, GPUChunkRejected, GPUCooldownActive
from runtime_diagnostics import render_gpu_recovery


class GPURecoveryDiagnosticsTests(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "fixture.wav"
        with wave.open(str(self.path), "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(16000)
            wav.writeframes(b"\x00\x00" * 16000)
        self.now = 1000
        self.remote = Mock()
        self.client = ZeroGPUClient(self.root, "test/space", "test-token",
                                    client_factory=lambda *a, **kw: self.remote,
                                    clock=lambda: self.now)
        events = patch("zero_gpu.runtime_events")
        events.start()
        self.addCleanup(events.stop)

    def test_initial_and_success(self):
        self.assertEqual(self.client.recovery_status(),
                         {"last_outcome":"not_attempted","cooldown_seconds":0})
        self.remote.predict.return_value = {"segments": [], "language": ""}
        self.client.transcribe(self.path)
        self.assertEqual(self.client.recovery_status(),
                         {"last_outcome":"gpu_request_ok","cooldown_seconds":0})

    def test_request_failure_keeps_cause_during_cooldown_and_expiry(self):
        self.remote.predict.side_effect = RuntimeError("private remote detail")
        with self.assertRaises(RuntimeError):
            self.client.transcribe(self.path)
        self.assertEqual(self.client.recovery_status(),
                         {"last_outcome":"gpu_request_failed","cooldown_seconds":120})
        self.now += 30
        with self.assertRaises(GPUCooldownActive):
            self.client.transcribe(self.path)
        self.assertEqual(self.remote.predict.call_count, 1)
        self.assertEqual(self.client.recovery_status()["cooldown_seconds"], 90)
        self.now += 90
        self.assertEqual(self.client.recovery_status(),
                         {"last_outcome":"gpu_request_failed","cooldown_seconds":0})
        self.remote.predict.side_effect = None
        self.remote.predict.return_value = {"segments": [], "language": ""}
        self.client.transcribe(self.path)
        self.assertEqual(self.client.recovery_status()["last_outcome"], "gpu_request_ok")

    def test_worker_failure_and_repeated_rejections_keep_existing_cooldowns(self):
        self.remote.predict.return_value = {"error":"worker_inference_failed"}
        with self.assertRaises(RuntimeError):
            self.client.transcribe(self.path)
        self.assertEqual(self.client.recovery_status(),
                         {"last_outcome":"gpu_worker_inference_failed","cooldown_seconds":120})
        self.now += 120
        self.remote.predict.return_value = {"error":"invalid_result"}
        for cooldown in (0, 30):
            with self.assertRaises(GPUChunkRejected):
                self.client.transcribe(self.path)
            self.assertEqual(self.client.recovery_status(),
                             {"last_outcome":"gpu_result_rejected","cooldown_seconds":cooldown})

    def test_render_excludes_unrecognized_or_private_values(self):
        def render(status):
            return "\n".join(render_gpu_recovery(SimpleNamespace(recovery_status=lambda: status)))
        self.assertIn("90", render({"last_outcome":"gpu_request_failed","cooldown_seconds":90}))
        self.assertEqual(render({"last_outcome":"private detail","cooldown_seconds":"private"}), "")
        self.assertEqual(render({"last_outcome":[],"cooldown_seconds":True}), "")
        self.assertEqual(render({"cooldown_seconds":121}), "")
        self.assertEqual(render_gpu_recovery(None), [])
