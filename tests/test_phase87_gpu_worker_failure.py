"""Worker phase markers, privacy and unchanged CPU recovery cooldown."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
import wave

from runtime_safety import RuntimeEvents
from zero_gpu import (_run_worker_chunk, ZeroGPUClient, GPUCooldownActive,
                      GPUChunkRejected, WORKER_FAILURES)


class WorkerPhaseTests(TestCase):
    def test_unavailable_and_audio_failure_are_fixed_markers(self):
        self.assertEqual(_run_worker_chunk(None, {}, ".", "private", "", 5),
                         {"error": "worker_unavailable"})
        with patch.dict("sys.modules", {"numpy": SimpleNamespace()}):
            with patch("zero_gpu.read_ticket", side_effect=OSError("private path")):
                with self.assertLogs("zero_gpu", level="WARNING") as logs:
                    result = _run_worker_chunk(Mock(), {}, ".", "private", "", 5)
                self.assertEqual(result, {"error": "worker_audio_failed"})
                self.assertNotIn("private", "\n".join(logs.output))

    def test_inference_failure_and_valid_result(self):
        # Use an actual sequence as the normalized array for the stub pipeline.
        class Array:
            def astype(self, dtype):
                return self
            def __truediv__(self, scale):
                return [0.0] * 16000
        np = SimpleNamespace(frombuffer=Mock(return_value=Array()), float32=object())
        pipe = Mock(side_effect=RuntimeError("private inference detail"))
        with patch.dict("sys.modules", {"numpy": np}), patch("zero_gpu.read_ticket", return_value=b"\x00\x00"*16000):
            with self.assertLogs("zero_gpu", level="WARNING") as logs:
                result = _run_worker_chunk(pipe, {}, ".", "private", "en", 5)
            self.assertEqual(result, {"error": "worker_inference_failed"})
            self.assertNotIn("private", "\n".join(logs.output))
            pipe.side_effect = None
            pipe.return_value = {"chunks":[{"text":"Test","timestamp":(0.0,0.5),"language":"en"}]}
            self.assertEqual(_run_worker_chunk(pipe, {}, ".", "private", "en", 5),
                             {"segments":[[0.0,0.5,"Test"]],"language":"en"})
            pipe.assert_called_with({"raw":[0.0]*16000,"sampling_rate":16000},
                                    return_timestamps=True,return_language=True,
                                    generate_kwargs={"task":"transcribe","num_beams":5,"language":"en"})
            # Automatic language detection must not send a forced language.
            self.assertEqual(_run_worker_chunk(pipe, {}, ".", "private", "", 5),
                             {"segments":[[0.0,0.5,"Test"]],"language":"en"})
            pipe.assert_called_with({"raw":[0.0]*16000,"sampling_rate":16000},
                                    return_timestamps=True,return_language=True,
                                    generate_kwargs={"task":"transcribe","num_beams":5})

    def test_client_keeps_transport_cooldown_and_cleans_ticket(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.wav"
            with wave.open(str(source), "wb") as stream:
                stream.setparams((1,2,16000,0,"NONE","not compressed"))
                stream.writeframes(b"\x00\x00"*16000)
            for marker, code in WORKER_FAILURES.items():
                with self.subTest(marker=marker):
                    events = RuntimeEvents()
                    remote = Mock()
                    remote.predict.return_value = {"error":marker}
                    client = ZeroGPUClient(root, "owner/private", "synthetic",
                                           client_factory=Mock(return_value=remote),
                                           clock=lambda: 10.0)
                    with patch("zero_gpu.runtime_events", events):
                        with self.assertRaisesRegex(RuntimeError, "^GPU worker execution failed$"):
                            client.transcribe(source, language="en")
                        with self.assertRaises(GPUCooldownActive):
                            client.transcribe(source, language="en")
                    remote.predict.assert_called_once()
                    self.assertEqual(list(root.iterdir()), [source])
                    self.assertEqual(client.state, "fallback")
                    self.assertEqual(client._retry_after, 130.0)
                    self.assertIn("transcribe | fallback | "+code, events.report())
                    self.assertNotIn("synthetic", events.report())

    def test_unknown_marker_is_not_trusted(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.wav"
            with wave.open(str(source), "wb") as stream:
                stream.setparams((1,2,16000,0,"NONE","not compressed"))
                stream.writeframes(b"\x00\x00"*16000)
            remote = Mock()
            remote.predict.return_value = {"error":"private unsupported marker"}
            client = ZeroGPUClient(root, "owner/private", "synthetic",
                                   client_factory=Mock(return_value=remote))
            events = RuntimeEvents()
            with patch("zero_gpu.runtime_events", events):
                with self.assertRaises(GPUChunkRejected):
                    client.transcribe(source, language="en")
            self.assertIn("gpu_result_rejected", events.report())
            self.assertNotIn("private unsupported marker", events.report())
