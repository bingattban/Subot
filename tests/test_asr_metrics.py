import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from asr_metrics import ASRMetrics
from long_audio import LongAudio
from zero_gpu import ZeroGPUClient, read_ticket


def wav_file(path, seconds=2):
    with wave.open(str(path),"wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(16000)
        writer.writeframes(bytes(2)*16000*seconds)


class MetricsTests(unittest.TestCase):
    def test_bounded_aggregate_and_rtf(self):
        metrics=ASRMetrics()
        metrics.record("gpu_ok",60,15)
        metrics.record("gpu_ok",30,15)
        metrics.record("gpu_cache",60)
        for event,seconds,elapsed in (("private",1,1),("cpu_ok",float("nan"),1),
                                      ("cpu_ok",1,-1),("cpu_ok",True,1)):
            metrics.record(event,seconds,elapsed)
        self.assertEqual(metrics.snapshot()["gpu_ok"],(2,90,30))
        self.assertEqual(metrics.snapshot()["cpu_ok"],(0,0,0))
        self.assertNotIn("private",metrics.snapshot())
        self.assertIn("RTF 0.333","\n".join(metrics.render()))
        copy=metrics.snapshot()
        copy.clear()
        self.assertEqual(metrics.snapshot()["gpu_cache"],(1,60,0))

    def test_gpu_recovery_and_checkpoint_metrics(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            source=root/"source.wav"
            wav_file(source)
            engine=LongAudio(root/"checkpoints",chunk_seconds=1)
            metrics=ASRMetrics()
            gpu=ZeroGPUClient(root,"owner/space","test-token")
            segment=SimpleNamespace(start=0,end=.5,text="hello")
            response=([segment],SimpleNamespace(language="en",duration=1))
            gpu.transcribe=Mock(side_effect=[RuntimeError("unavailable"),response])
            cpu=SimpleNamespace(transcribe=Mock(return_value=response))
            factory=Mock(return_value=cpu)
            def run():
                return engine.transcribe(gpu,source,2,"gpu-profile",{},lambda lang:lang,
                    lambda seconds:str(seconds),fallback_factory=factory,
                    fallback_profile="cpu-profile",fallback_options={})
            with patch("long_audio.asr_metrics",metrics):
                first=run()
                self.assertTrue(first[-1])
                self.assertEqual(metrics.snapshot()["gpu_failed"][0],1)
                self.assertEqual(metrics.snapshot()["gpu_ok"][0],1)
                self.assertEqual(metrics.snapshot()["cpu_ok"][0],1)
                self.assertEqual(run(),first)
            self.assertEqual(metrics.snapshot()["gpu_cache"][0],1)
            self.assertEqual(metrics.snapshot()["cpu_cache"][0],1)
            self.assertEqual(gpu.transcribe.call_count,2)
            cpu.transcribe.assert_called_once()
            factory.assert_called_once()

    def test_runtime_manifests(self):
        from runtime_safety import FINGERPRINT_FILES
        from tools.publish_space import MANAGED, PRIVATE
        self.assertEqual(FINGERPRINT_FILES.count("asr_metrics.py"),1)
        self.assertEqual(MANAGED.count("asr_metrics.py"),1)
        self.assertFalse(set(MANAGED)&set(PRIVATE))


class TicketTests(unittest.TestCase):
    def test_ticket_contains_only_validated_samples(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            source=root/"source.wav"
            wav_file(source,1)
            with source.open("ab") as stream:
                stream.write(b"EXTRA_METADATA"*10000)
            remote=Mock()
            def predict(ticket,language,beam,**kwargs):
                path=root/(ticket+".wav")
                self.assertEqual(path.stat().st_size,32044)
                self.assertEqual(read_ticket(root,ticket),bytes(32000))
                return {"segments":[[0,.5,"hello"]],"language":"en"}
            remote.predict.side_effect=predict
            client=ZeroGPUClient(root,"owner/space","test-token",client_factory=Mock(return_value=remote))
            segments,info=client.transcribe(source)
            self.assertEqual(info.duration,1)
            self.assertEqual(segments[0].text,"hello")
            self.assertEqual(list(root.glob("*.claimed")),[])
            self.assertEqual(list(root.glob("*.wav")),[source])

    def test_truncated_samples_rejected_before_remote_request(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            source=root/"source.wav"
            wav_file(source,1)
            with source.open("r+b") as stream:
                stream.truncate(100)
            factory=Mock()
            client=ZeroGPUClient(root,"owner/space","test-token",client_factory=factory)
            with self.assertRaisesRegex(ValueError,"Incomplete local GPU audio"):
                client.transcribe(source)
            factory.assert_not_called()
            ticket="a"*64
            source.rename(root/(ticket+".wav"))
            with self.assertRaisesRegex(ValueError,"Incomplete GPU audio"):
                read_ticket(root,ticket)
            self.assertEqual(list(root.iterdir()),[])


if __name__=="__main__":
    unittest.main()
