import ast
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock
from long_audio import NoSpeechDetected
from long_video import Window, WindowResult, RATE
from long_video_decode import decode_window
from video_duration import VideoDurationError


SRT = "1\n00:00:00,000 --> 00:00:01,000\nhello\n"
AR = "1\n00:00:00,000 --> 00:00:01,000\nمرحبا\n"


class DecoderAdapterTests(unittest.TestCase):
    def setUp(self):
        self.service = SimpleNamespace(
            whisper_beam=5, hotwords="example", _opus_fallback=False,
            long_audio=SimpleNamespace(transcribe=Mock(return_value=(SRT,"en",2,False))),
            _normalize_lang=Mock(), _format_timestamp=Mock(),
            _validate_transcript=Mock(),
            _translate_subtitle_content=Mock(return_value=AR))
        self.window = Window(0,2*RATE)
        self.model = object()

    def decode(self):
        return decode_window(self.service,self.model,Path("local.wav"),self.window,"key")

    def test_foreign_window_reuses_existing_engines(self):
        result=self.decode()
        self.assertEqual(result,WindowResult(AR))
        args=self.service.long_audio.transcribe.call_args.args
        self.assertEqual(args[:5],(self.model,Path("local.wav"),2,"key",
                                    {"beam_size":5,"vad_filter":True,"hotwords":"example"}))
        self.service._validate_transcript.assert_called_once_with(SRT,"en",2)
        self.service._translate_subtitle_content.assert_called_once_with(SRT,"en")

    def test_arabic_window_not_retranslated(self):
        self.service.long_audio.transcribe.return_value=(AR,"ar",2,False)
        self.assertEqual(self.decode(),WindowResult(AR))
        self.service._translate_subtitle_content.assert_not_called()

    def test_only_typed_complete_silence_is_silent(self):
        self.service.long_audio.transcribe.side_effect=NoSpeechDetected("silent")
        self.assertEqual(self.decode(),WindowResult("",silent=True))
        self.service._translate_subtitle_content.assert_not_called()
        self.service.long_audio.transcribe.side_effect=RuntimeError("decoder failed")
        with self.assertRaisesRegex(RuntimeError,"decoder failed"):
            self.decode()

    def test_measurement_mismatch_or_overlimit_rejected(self):
        for duration in (1,18001):
            self.service.long_audio.transcribe.return_value=(SRT,"en",duration,False)
            with self.assertRaises(VideoDurationError):
                self.decode()
        self.service._translate_subtitle_content.assert_not_called()

    def test_mixed_engine_result_not_checkpointed_as_primary(self):
        self.service.long_audio.transcribe.return_value=(SRT,"en",2,True)
        self.assertEqual(self.decode(),WindowResult(AR,cacheable=False))
        self.service.long_audio.transcribe.return_value=(SRT,"en",2,False)
        def translate(*args):
            self.service._opus_fallback=True
            return AR
        self.service._translate_subtitle_content.side_effect=translate
        self.assertEqual(self.decode(),WindowResult(AR,cacheable=False))


class ServiceEntrypointTests(unittest.TestCase):
    def setUp(self):
        tree=ast.parse((Path(__file__).resolve().parents[1]/"subtitle_service.py").read_text())
        cls=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=="SubtitleService")
        method=next(n for n in cls.body if isinstance(n,ast.FunctionDef) and
                    n.name=="generate_confirmed_long_video_from_pcm")
        self.job=Mock()
        self.job.get.return_value="active"
        self.coordinator=Mock()
        self.coordinator.return_value.run.return_value=AR
        self.decode=Mock(return_value=WindowResult(AR))
        env={"VideoDurationError":VideoDurationError,"_CURRENT_JOB_ID":self.job,
             "LongVideoWindows":self.coordinator,"decode_window":self.decode,"RATE":RATE}
        exec(compile(ast.Module(body=[method],type_ignores=[]),"<service-entry>","exec"),env)
        self.entry=env[method.name]
        self.service=SimpleNamespace(
            _cache_key=Mock(return_value="profile"),_transcript_key=Mock(return_value="raw-profile"),
            long_audio=SimpleNamespace(root=Path("checkpoints"),chunk_seconds=900),
            _get_whisper_model=Mock(),_emit_progress=Mock(),
            _generate_output_formats=Mock(return_value={"srt":"local.srt"}))

    def test_confirmation_and_active_job_required(self):
        with self.assertRaises(VideoDurationError):
            self.entry(self.service,"file.wav",18001,"identity")
        self.job.get.return_value=None
        with self.assertRaises(VideoDurationError):
            self.entry(self.service,"file.wav",18001,"identity",confirmed=True)
        self.coordinator.assert_not_called()
        self.service._get_whisper_model.assert_not_called()

    def test_cache_only_run_does_not_load_model(self):
        self.assertEqual(self.entry(self.service,"file.wav",18001,"identity",confirmed=True),
                         {"srt":"local.srt"})
        self.coordinator.assert_called_once_with(Path("checkpoints/long-video"))
        self.service._get_whisper_model.assert_not_called()
        self.service._generate_output_formats.assert_called_once_with(AR)

    def test_model_loaded_once_for_multiple_uncached_windows(self):
        def run(source,duration,identity,profile,decode,**kwargs):
            self.assertTrue(kwargs["confirmed"])
            decode(Path("a.wav"),Window(0,2*RATE),"first")
            decode(Path("b.wav"),Window(2*RATE,2*RATE),"second")
            return AR
        self.coordinator.return_value.run.side_effect=run
        self.entry(self.service,"file.wav",18001,"identity",confirmed=True)
        self.service._get_whisper_model.assert_called_once()
        self.assertEqual(self.decode.call_count,2)

    def test_manifest(self):
        from runtime_safety import FINGERPRINT_FILES
        from tools.publish_space import MANAGED, PRIVATE
        self.assertEqual(FINGERPRINT_FILES.count("long_video_decode.py"),1)
        self.assertEqual(MANAGED.count("long_video_decode.py"),1)
        self.assertFalse(set(PRIVATE)&set(MANAGED))


if __name__=="__main__":
    unittest.main()
