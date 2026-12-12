"""Execute the actual Whisper orchestration without loading models or media."""
import ast
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from video_duration import VideoDurationError
from long_audio import ChunkFallbackError
from runtime_safety import RuntimeEvents

ROOT=Path(__file__).resolve().parents[1]
URL="https://example.com/video?sig=synthetic"
RAW="1\n00:00:00,000 --> 00:00:01,000\nHello\n"
AR="1\n00:00:00,000 --> 00:00:01,000\nمرحبا\n"
OUTPUTS={"srt":"job.srt","vtt":"job.vtt","txt":"job.txt"}


def real_orchestrator():
    tree=ast.parse((ROOT/"subtitle_service.py").read_text(encoding="utf-8"))
    service=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=="SubtitleService")
    fn=next(n for n in service.body if isinstance(n,ast.FunctionDef) and n.name=="generate_subtitles_with_whisper")
    # Avoid importing Whisper/Argos/torch and constructing the real service.
    env={"ProgressCallback":object,"Dict":dict,"VideoDurationError":VideoDurationError,
         "ChunkFallbackError":ChunkFallbackError,
         "require_video_info":lambda data:data["duration"],"check_audio_duration":Mock(return_value=60),
         "Path":Path,"shutil":Mock(),"logger":Mock(),
         "time":SimpleNamespace(monotonic=Mock(side_effect=[10.0,12.5])),
         "runtime_events":RuntimeEvents()}
    exec(compile(ast.Module(body=[fn],type_ignores=[]),"<orchestration>","exec"),env)
    return env[fn.name],env


class WhisperCacheTests(TestCase):
    def setUp(self):
        self.generate,self.env=real_orchestrator()
        s=Mock()
        self.s=s
        s._normalize_url.side_effect=lambda x:x
        s._get_full_video_info.return_value={"duration":60}
        s._whisper_profile.return_value=0
        s.whisper_model_name="small"
        s.hotwords=""
        s.whisper_beam=5
        s.zero_gpu=Mock()
        s.long_audio_enabled=True
        s._transcript_key.side_effect=lambda *a,**kw:"gpu" if kw.get("gpu") else "cpu"
        s._cache_key.side_effect=lambda kind,url,key:"output-"+key
        s._get_cached_outputs.return_value=None
        s._read_transcript.return_value=None
        s._download_video_audio_only.return_value="job/audio.wav"
        s.gpu_audio.transcribe.return_value=(RAW,"en",60,False)
        s._transcribe_audio.return_value=(RAW,"en",60,False)
        s._translate_subtitle_content.return_value=AR
        s._generate_output_formats.return_value=OUTPUTS
        s._store_cached_outputs.return_value=OUTPUTS

    def run_job(self):
        return self.generate(self.s,URL)

    def test_gpu_output_hit_skips_all_work(self):
        self.s._get_cached_outputs.return_value=OUTPUTS
        self.assertEqual(self.run_job(),OUTPUTS)
        self.s._get_cached_outputs.assert_called_once_with("output-gpu")
        self.s._read_transcript.assert_not_called()
        self.s._download_video_audio_only.assert_not_called()
        self.s._translate_subtitle_content.assert_not_called()
        report=self.env["runtime_events"].report()
        self.assertIn("audio_output_cache",report)
        self.assertNotIn("audio_decode_pipeline",report)
        self.env["time"].monotonic.assert_not_called()

    def test_gpu_raw_preferred_to_cpu_cache(self):
        self.s._read_transcript.side_effect=lambda key:(RAW,"en") if key=="gpu" else None
        self.assertEqual(self.run_job(),OUTPUTS)
        self.s._get_cached_outputs.assert_called_once_with("output-gpu")
        self.s._download_video_audio_only.assert_not_called()
        self.s._translate_subtitle_content.assert_called_once()
        self.s._generate_output_formats.assert_called_once_with(AR)
        self.s._store_cached_outputs.assert_called_once_with("output-gpu",OUTPUTS)

    def test_cpu_output_hit_before_download_or_gpu(self):
        self.s._get_cached_outputs.side_effect=lambda key:OUTPUTS if key=="output-cpu" else None
        self.assertEqual(self.run_job(),OUTPUTS)
        self.s._download_video_audio_only.assert_not_called()
        self.s.gpu_audio.transcribe.assert_not_called()
        self.s._get_whisper_model.assert_not_called()
        self.s._translate_subtitle_content.assert_not_called()

    def test_cpu_raw_hit_reuses_arabic_pipeline_and_cpu_key(self):
        self.s._read_transcript.side_effect=lambda key:(RAW,"en") if key=="cpu" else None
        self.assertEqual(self.run_job(),OUTPUTS)
        self.s._download_video_audio_only.assert_not_called()
        self.s.gpu_audio.transcribe.assert_not_called()
        self.s._translate_subtitle_content.assert_called_once_with(RAW,"en",progress_callback=None)
        self.s._generate_output_formats.assert_called_once_with(AR)
        self.s._store_cached_outputs.assert_called_once_with("output-cpu",OUTPUTS)
        self.s._write_transcript.assert_not_called()

    def test_arabic_raw_stays_unchanged(self):
        self.s._read_transcript.side_effect=lambda key:(AR,"ar") if key=="cpu" else None
        self.run_job()
        self.s._translate_subtitle_content.assert_not_called()
        self.s._generate_output_formats.assert_called_once_with(AR)

    def test_fresh_gpu_decode_retains_decoder_specific_key(self):
        self.assertEqual(self.run_job(),OUTPUTS)
        self.s._download_video_audio_only.assert_called_once()
        self.s.gpu_audio.transcribe.assert_called_once()
        self.s._get_whisper_model.assert_not_called()
        self.s._write_transcript.assert_called_once_with("gpu",RAW,"en",60)
        self.s._store_cached_outputs.assert_called_once_with("output-gpu",OUTPUTS)
        report=self.env["runtime_events"].report()
        self.assertIn("audio_decode_pipeline | audio_seconds=60.000 | elapsed=2.50s",report)
        self.assertEqual(self.env["time"].monotonic.call_count,2)

    def test_gpu_failure_cpu_fallback_keeps_cpu_key(self):
        self.s.gpu_audio.transcribe.side_effect=RuntimeError("synthetic")
        self.assertEqual(self.run_job(),OUTPUTS)
        self.s._get_whisper_model.assert_called_once()
        self.s._transcribe_audio.assert_called_once()
        self.s._write_transcript.assert_called_once_with("cpu",RAW,"en",60)
        self.s._store_cached_outputs.assert_called_once_with("output-cpu",OUTPUTS)
        self.assertEqual(self.s.zero_gpu.state,"fallback")

    def test_cpu_cache_appearing_during_gpu_failure(self):
        self.s.gpu_audio.transcribe.side_effect=RuntimeError("synthetic")
        self.s._get_cached_outputs.side_effect=[None,None,OUTPUTS]
        self.assertEqual(self.run_job(),OUTPUTS)
        self.s._get_whisper_model.assert_not_called()
        self.s._translate_subtitle_content.assert_not_called()
        self.env["shutil"].rmtree.assert_called_once_with(Path("job"),ignore_errors=True)
        report=self.env["runtime_events"].report()
        self.assertIn("audio_cpu_cache",report)
        self.assertNotIn("audio_decode_pipeline",report)

    def test_cpu_raw_appearing_during_gpu_failure_is_not_fresh_decode(self):
        self.s.gpu_audio.transcribe.side_effect=RuntimeError("synthetic")
        self.s._read_transcript.side_effect=[None,None,(RAW,"en")]
        self.assertEqual(self.run_job(),OUTPUTS)
        self.s._get_whisper_model.assert_not_called()
        self.s._transcribe_audio.assert_not_called()
        report=self.env["runtime_events"].report()
        self.assertIn("audio_cpu_cache",report)
        self.assertNotIn("audio_decode_pipeline",report)
        self.s._store_cached_outputs.assert_called_once_with("output-cpu",OUTPUTS)

    def test_mixed_decode_preserves_output_without_pure_decoder_cache(self):
        self.s.gpu_audio.transcribe.return_value=(RAW,"en",60,True)
        self.assertEqual(self.run_job(),OUTPUTS)
        self.s._translate_subtitle_content.assert_called_once_with(RAW,"en",progress_callback=None)
        self.s._generate_output_formats.assert_called_once_with(AR)
        self.s._write_transcript.assert_not_called()
        self.s._store_cached_outputs.assert_not_called()
        self.s._transcribe_audio.assert_not_called()
        kwargs=self.s.gpu_audio.transcribe.call_args.kwargs
        self.assertEqual(kwargs["fallback_profile"],"cpu")
        self.assertEqual(kwargs["fallback_options"],{"beam_size":5,"vad_filter":True})
        self.assertTrue(callable(kwargs["fallback_factory"]))

    def test_double_chunk_failure_does_not_restart_entire_audio(self):
        self.s.gpu_audio.transcribe.side_effect=ChunkFallbackError("synthetic double failure")
        with self.assertRaises(ChunkFallbackError):
            self.run_job()
        self.assertIn("| video | transcribe | failed",self.env["runtime_events"].report())
        self.assertNotIn("audio_decode_pipeline",self.env["runtime_events"].report())
        self.s._get_whisper_model.assert_not_called()
        self.s._transcribe_audio.assert_not_called()
        self.s.long_audio.transcribe.assert_not_called()
        self.s._write_transcript.assert_not_called()
        self.s._store_cached_outputs.assert_not_called()
        self.s._generate_output_formats.assert_not_called()
        self.s._translate_subtitle_content.assert_not_called()
        self.assertEqual(self.s._get_cached_outputs.call_count,2)
        self.env["shutil"].rmtree.assert_called_once_with(Path("job"),ignore_errors=True)

    def test_cpu_only_no_duplicate_cache_lookup(self):
        self.s.zero_gpu=None
        self.s._read_transcript.return_value=(RAW,"en")
        self.run_job()
        self.s._get_cached_outputs.assert_called_once_with("output-cpu")
        self.s._read_transcript.assert_called_once_with("cpu")
        self.s._download_video_audio_only.assert_not_called()

    def test_hotwords_keep_gpu_disabled(self):
        self.s.hotwords="custom"
        self.run_job()
        self.s.gpu_audio.transcribe.assert_not_called()
        self.s._write_transcript.assert_called_once_with("cpu",RAW,"en",60)

    def test_batch_fallback_not_cached_under_wrong_profile(self):
        self.s.zero_gpu=None
        self.s._whisper_profile.return_value=4
        self.s._transcribe_audio.return_value=(RAW,"en",60,True)
        self.run_job()
        self.s._write_transcript.assert_not_called()
        self.s._store_cached_outputs.assert_not_called()

    def test_error_logs_do_not_include_raw_secret(self):
        self.s._download_video_audio_only.side_effect=RuntimeError("private-secret")
        with self.assertRaisesRegex(RuntimeError,"private-secret"):
            self.run_job()
        self.assertNotIn("private-secret",str(self.env["logger"].error.call_args))
        report=self.env["runtime_events"].report()
        self.assertIn("| video | download | failed | audio_acquisition_failed",report)
        self.assertNotIn("| video | transcribe | failed",report)
        self.assertNotIn("private-secret",report)
        self.assertNotIn(URL,report)
