"""Offline performance regressions: GPU recovery and batched persistence."""
import tempfile
import wave
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock
from zero_gpu import (ZeroGPUClient, GPU_RETRY_COOLDOWN, GPU_INVALID_RESULT_COOLDOWN,
                      GPUCooldownActive, GPUChunkRejected, worker_result)
from persistent_memory import PersistentMemory
from translation_memory import TranslationMemory

class GPURecoveryTests(TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.wav=self.root/"input.wav"
        with wave.open(str(self.wav),"wb") as stream:
            stream.setnchannels(1)
            stream.setsampwidth(2)
            stream.setframerate(16000)
            stream.writeframes(b"\x00\x00"*16000)
        self.now=100
        self.remote=Mock()
        self.factory=Mock(return_value=self.remote)
        self.client=ZeroGPUClient(self.root,"example/test","synthetic",self.factory,clock=lambda:self.now)

    def test_failure_cooldown_and_successful_recovery(self):
        self.remote.predict.side_effect=[RuntimeError("synthetic failure"),
            {"segments":[[0,0.5,"hello"]],"language":"en"}]
        with self.assertRaises(RuntimeError):
            self.client.transcribe(self.wav)
        self.assertEqual(self.client.state,"fallback")
        self.now+=GPU_RETRY_COOLDOWN-1
        with self.assertRaises(RuntimeError):
            self.client.transcribe(self.wav)
        self.remote.predict.assert_called_once()
        self.factory.assert_called_once()
        self.now+=1
        cues,info=self.client.transcribe(self.wav)
        self.assertEqual(cues[0].text,"hello")
        self.assertEqual(info.language,"en")
        self.assertEqual(self.client.state,"success")
        self.assertEqual(self.factory.call_count,2)
        self.assertEqual(list(self.root.glob("*.wav")),[self.wav])

    def test_invalid_local_input_not_remote_failure(self):
        with self.assertRaises(FileNotFoundError):
            self.client.transcribe(self.root/"missing.wav")
        self.remote.predict.return_value={"segments":[[0,0.5,"hello"]],"language":"en"}
        self.client.transcribe(self.wav)
        self.remote.predict.assert_called_once()

    def test_single_bad_result_recovers_next_chunk_without_reconnecting(self):
        self.remote.predict.side_effect=[{"error":"invalid_result"},
            {"segments":[[0,.5,"hello"]],"language":"en"}]
        with self.assertRaises(GPUChunkRejected):
            self.client.transcribe(self.wav)
        self.assertEqual(self.client.state,"fallback")
        cues, info = self.client.transcribe(self.wav)
        self.assertEqual(cues[0].text,"hello")
        self.assertEqual(info.language,"en")
        self.assertEqual(self.remote.predict.call_count,2)
        self.factory.assert_called_once()
        self.assertEqual(list(self.root.glob("*.wav")),[self.wav])

    def test_repeated_bad_results_trigger_short_cooldown(self):
        self.remote.predict.side_effect=[{"error":"invalid_result"},
            {"segments":[[0,999,"invalid timing"]],"language":"en"},
            {"segments":[[0,.5,"hello"]],"language":"en"}]
        for _ in range(2):
            with self.assertRaises(GPUChunkRejected):
                self.client.transcribe(self.wav)
        self.now += GPU_INVALID_RESULT_COOLDOWN-1
        with self.assertRaises(GPUCooldownActive):
            self.client.transcribe(self.wav)
        self.assertEqual(self.remote.predict.call_count,2)
        self.now += 1
        self.client.transcribe(self.wav)
        self.assertEqual(self.remote.predict.call_count,3)
        self.factory.assert_called_once()
        self.assertEqual(self.client.state,"success")

    def test_success_resets_rejection_streak(self):
        valid={"segments":[[0,.5,"hello"]],"language":"en"}
        bad={"error":"invalid_result"}
        self.remote.predict.side_effect=[bad,valid,bad,valid]
        for _ in range(2):
            with self.assertRaises(GPUChunkRejected):
                self.client.transcribe(self.wav)
            self.client.transcribe(self.wav)
        self.assertEqual(self.remote.predict.call_count,4)

    def test_worker_marker_does_not_expose_rejected_content(self):
        result={"chunks":[{"timestamp":(None,.5),"text":"private synthetic text","language":"en"}]}
        with self.assertLogs("zero_gpu",level="WARNING") as logs:
            self.assertEqual(worker_result(result,{},1,"en"),{"error":"invalid_result"})
        self.assertNotIn("private synthetic text","\n".join(logs.output))
        result={"chunks":[{"timestamp":(0,.5),"text":"valid","language":"en"}]}
        self.assertEqual(worker_result(result,{},1,"en"),
                         {"segments":[[0,.5,"valid"]],"language":"en"})

    def test_opaque_remote_failure_keeps_original_cooldown(self):
        self.remote.predict.side_effect=RuntimeError("private synthetic remote error")
        with self.assertRaises(RuntimeError):
            self.client.transcribe(self.wav)
        self.now += GPU_INVALID_RESULT_COOLDOWN
        with self.assertRaises(GPUCooldownActive):
            self.client.transcribe(self.wav)
        self.remote.predict.assert_called_once()

class BatchMemoryTests(TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.path=self.root/"memory.sqlite3"

    def test_batch_single_transaction_and_namespace(self):
        p=PersistentMemory(self.path,"model",100)
        self.addCleanup(p.close)
        statements=[]
        p._conn.set_trace_callback(statements.append)
        p.set_many([("a","أ"),("b","ب"),("c","ج")])
        self.assertEqual(sum(s.startswith("BEGIN") for s in statements),1)
        self.assertEqual(sum(s=="COMMIT" for s in statements),1)
        self.assertEqual(p.get("b"),"ب")
        p.switch_namespace("other")
        self.assertIsNone(p.get("b"))
        p.switch_namespace("model")
        self.assertEqual(p.get("b"),"ب")

    def test_batch_reopen_and_ram_only_fallback(self):
        m=TranslationMemory(str(self.root/"missing.json"),persistent_path=self.path)
        m.set_many("en","ar",[("hello","مرحبا"),("world","العالم"),("","bad")])
        self.assertEqual(m.get("en","ar","hello"),"مرحبا")
        m.close()
        reopened=TranslationMemory(str(self.root/"missing.json"),persistent_path=self.path)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.get("en","ar","world"),"العالم")
        reopened._persistent.close()
        reopened.set_many("en","ar",[("new","جديد")])
        self.assertEqual(reopened.get("en","ar","new"),"جديد")

    def test_batch_prune_and_single_write_compatibility(self):
        p=PersistentMemory(self.path,"model",2)
        self.addCleanup(p.close)
        p.set_many([("a","أ"),("b","ب"),("c","ج")])
        self.assertEqual(p._conn.execute("SELECT COUNT(*) FROM translations").fetchone()[0],2)
        p.set("d","د")
        self.assertEqual(p.get("d"),"د")
