"""Test explicit long-interval batching, VAD and isolated contextual recovery."""
import ast
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
from unittest import TestCase
from unittest.mock import Mock, patch
from long_audio import BatchedChunkDecoder, ChunkTimingError, LongAudio

def result(text):
    return iter([NS(start=.1,end=.5,text=text)]),NS(language="en")

class LongBatchTests(TestCase):
    def test_lazy_pipeline_preserves_beam_vad_and_language(self):
        model=Mock()
        factory=Mock()
        decoder=BatchedChunkDecoder(model,2,factory)
        factory.assert_not_called()
        decoder.transcribe("audio.wav",beam_size=5,vad_filter=True,language="fr",condition_on_previous_text=True)
        factory.assert_called_once_with(model=model)
        factory.return_value.transcribe.assert_called_once_with("audio.wav",batch_size=2,beam_size=5,vad_filter=True,language="fr")
        decoder.transcribe("next.wav",vad_filter=True)
        factory.assert_called_once()

    def test_invalid_sizes_and_no_vad_rejected(self):
        for size in (0,9,True,2.5):
            with self.assertRaises(ValueError):
                BatchedChunkDecoder(Mock(),size)
        factory=Mock()
        decoder=BatchedChunkDecoder(Mock(),2,factory)
        with self.assertRaises(ChunkTimingError):
            decoder.transcribe("audio.wav",vad_filter=False)
        factory.assert_not_called()

    def test_batch_timing_failure_recovers_only_one_interval_and_reuses_it(self):
        with TemporaryDirectory() as temp:
            root=Path(temp)
            source=root/"audio.bin"
            source.write_bytes(b"synthetic")
            model,factory=Mock(),Mock()
            pipeline=factory.return_value
            pipeline.transcribe.side_effect=[result("first"),
                (iter([NS(start=0,end=4,text="invalid timing")]),NS(language="en")),
                result("third")]
            model.transcribe.return_value=result("middle")
            decoder=BatchedChunkDecoder(model,2,factory)
            audio=LongAudio(root/"checkpoints",chunk_seconds=1)
            def run():
                return audio.transcribe(decoder,source,3,"batch-profile",
                    {"beam_size":5,"vad_filter":True},lambda x:x,lambda x:f"{x:.3f}",
                    fallback_factory=lambda:model,fallback_profile="contextual",
                    fallback_options={"beam_size":5,"vad_filter":True})
            with patch("long_audio.extract_chunk",side_effect=lambda *a:a[-1]):
                output=run()
                self.assertTrue(output[-1])
                self.assertIn("middle",output[0])
                self.assertEqual(pipeline.transcribe.call_count,3)
                model.transcribe.assert_called_once()
                self.assertTrue(model.transcribe.call_args.kwargs["condition_on_previous_text"])
                self.assertTrue(model.transcribe.call_args.kwargs["vad_filter"])
                pipeline.reset_mock()
                model.reset_mock()
                self.assertEqual(run(),output)
                pipeline.transcribe.assert_not_called()
                model.transcribe.assert_not_called()

    def test_profile_short_medium_long_and_disabled(self):
        root=Path(__file__).resolve().parents[1]
        tree=ast.parse((root/"subtitle_service.py").read_text())
        service=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=="SubtitleService")
        fn=next(n for n in service.body if isinstance(n,ast.FunctionDef) and n.name=="_whisper_profile")
        env={}
        exec(compile(ast.Module(body=[fn],type_ignores=[]),"<profile>","exec"),env)
        profile=env["_whisper_profile"]
        s=NS(whisper_batch_size=2,long_audio_enabled=True)
        self.assertEqual([profile(s,d) for d in (600,601,1799,1800,18000)],[2,0,0,2,2])
        s.long_audio_enabled=False
        self.assertEqual(profile(s,1800),0)
        s.long_audio_enabled=True
        s.whisper_batch_size=0
        self.assertEqual(profile(s,1800),0)
