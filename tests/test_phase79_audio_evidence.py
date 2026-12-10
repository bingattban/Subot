"""Audio download evidence from synthetic metadata and real generated media."""
import ast
import logging
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
from unittest import TestCase
from unittest.mock import Mock, patch

from runtime_safety import RuntimeEvents
from smart_audio import audio_inventory_counts, inspect_local_audio, LEGACY_FORMAT

ROOT = Path(__file__).resolve().parents[1]


class AudioEvidenceTests(TestCase):
    def test_inventory_counts_without_mutating_or_exposing_metadata(self):
        info = {"formats":[{"acodec":"opus","vcodec":"none","url":"private"},
                           {"acodec":"aac","vcodec":"h264"},
                           {"acodec":"none","vcodec":"h264"},
                           {"acodec":"aac","vcodec":None},
                           {"acodec":"unknown","vcodec":"h264"},None]}
        self.assertEqual(audio_inventory_counts(info),(1,1,3))
        self.assertEqual(info["formats"][0]["url"],"private")
        for invalid in (None, {}, {"formats":[]}, {"formats":[{}]*513}):
            self.assertIsNone(audio_inventory_counts(invalid))

    def test_real_audio_and_combined_media_are_distinguished(self):
        with TemporaryDirectory() as temp:
            root=Path(temp)
            audio=root/"source.wav"
            combined=root/"combined.mkv"
            multi=root/"multi.mkv"
            def run(*args):
                subprocess.run(["ffmpeg","-nostdin","-v","error","-y",*map(str,args)],
                               check=True,capture_output=True,timeout=30)
            run("-f","lavfi","-i","sine=frequency=440:sample_rate=16000",
                "-t","1","-c:a","pcm_s16le",audio)
            run("-f","lavfi","-i","color=c=black:s=64x64:r=5",
                "-i",audio,"-t","1","-c:v","mpeg4","-c:a","pcm_s16le",combined)
            run("-i",audio,"-i",audio,"-map","0:a","-map","1:a",
                "-c:a","pcm_s16le",multi)
            self.assertEqual(inspect_local_audio(audio),"audio_media_independent")
            self.assertEqual(inspect_local_audio(combined),"audio_media_combined")
            self.assertEqual(inspect_local_audio(multi),"audio_media_multiple_tracks")

    def test_real_embedded_cover_is_not_moving_video(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            audio = root / "audio.m4a"
            cover = root / "cover.png"
            covered = root / "covered.m4a"
            def run(*args):
                subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", *map(str,args)],
                               check=True, capture_output=True, timeout=30)
            run("-f", "lavfi", "-i", "sine=frequency=440:sample_rate=16000",
                "-t", "1", "-c:a", "aac", audio)
            run("-f", "lavfi", "-i", "color=c=black:s=64x64",
                "-frames:v", "1", "-threads", "1", cover)
            run("-i", audio, "-i", cover, "-map", "0:a", "-map", "1:v",
                "-c", "copy", "-disposition:v:0", "attached_pic", covered)
            self.assertEqual(inspect_local_audio(covered), "audio_media_independent")

    def test_video_disposition_requires_unambiguous_integer_flag(self):
        import json
        with TemporaryDirectory() as temp:
            media = Path(temp) / "sample.mp4"
            media.write_bytes(b"synthetic")
            with patch("smart_audio.subprocess.run") as run:
                for disposition in (None, {}, {"attached_pic": True},
                                    {"attached_pic": "1"}, {"attached_pic": 2}):
                    data = {"streams": [{"codec_type": "audio"},
                                       {"codec_type": "video", "disposition": disposition}]}
                    run.return_value = NS(stdout=json.dumps(data).encode())
                    self.assertEqual(inspect_local_audio(media), "audio_media_unknown")
                data = {"streams": [{"codec_type": "audio"},
                                   {"codec_type": "video", "disposition": {"attached_pic": 1}},
                                   {"codec_type": "video", "disposition": {"attached_pic": 0}}]}
                run.return_value = NS(stdout=json.dumps(data).encode())
                self.assertEqual(inspect_local_audio(media), "audio_media_combined")

    def test_unknown_and_failed_probe_are_nonfatal(self):
        with TemporaryDirectory() as temp:
            root=Path(temp)
            media=root/"file.mp4"
            media.write_bytes(b"synthetic")
            unknown=root/"file.m3u8"
            unknown.write_text("synthetic")
            link=root/"link.mp4"
            link.symlink_to(media)
            with patch("smart_audio.subprocess.run") as run:
                for p in (unknown,link,root/"missing.mp4"):
                    self.assertEqual(inspect_local_audio(p),"audio_media_unknown")
                run.assert_not_called()
                for data in (b"bad JSON",b"{}",b'{"streams":[{"codec_type":"private"}]}',b"x"*65537):
                    run.return_value=NS(stdout=data)
                    self.assertEqual(inspect_local_audio(media),"audio_media_unknown")
                args=run.call_args.args[0]
                self.assertEqual(args[args.index("-protocol_whitelist")+1],"file")
                self.assertEqual(run.call_args.kwargs["timeout"],10)
                run.side_effect=subprocess.TimeoutExpired("ffprobe",10)
                self.assertEqual(inspect_local_audio(media),"audio_media_unknown")

    def test_structured_events_expose_only_fixed_codes(self):
        events=RuntimeEvents()
        for code in ("audio_media_independent","audio_media_combined",
                     "audio_media_multiple_tracks","audio_media_unknown"):
            events.record("video","download","ok",detail=code,byte_count=123)
            self.assertIn(code+" | bytes=123",events.report())
        events.record("video","download","ok",detail="private_media_filename")
        self.assertNotIn("private_media_filename",events.report())

    def test_structured_inventory_has_strict_bounds_and_scope(self):
        events = RuntimeEvents()
        events.record("video", "metadata", "ok", detail="audio_selector_smart",
                      audio_inventory=(512, 0, 0))
        self.assertIn("independent=512 combined=0 unknown=0", events.report())
        for invalid in ((True, 0, 0), (1, 2, -1), (512, 1, 0),
                        ("private", 0, 0), (1, 2), [1, 2, 3]):
            events.record("video", "metadata", "partial", detail="audio_selector_legacy",
                          audio_inventory=invalid)
        events.record("video", "download", "ok", detail="audio_selector_smart",
                      audio_inventory=(1, 2, 3))
        events.record("tmdb", "metadata", "ok", detail="audio_selector_smart",
                      audio_inventory=(1, 2, 3))
        report = events.report()
        self.assertEqual(report.count("independent="), 1)
        self.assertNotIn("private", report)

    def test_actual_download_records_transfer_and_media_without_rejecting_unknown(self):
        import shutil
        tree=ast.parse((ROOT/"subtitle_service.py").read_text(encoding="utf-8"))
        cls=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=="SubtitleService")
        fn=next(n for n in cls.body if isinstance(n,ast.FunctionDef)
                and n.name=="_download_video_audio_only")
        events=RuntimeEvents()
        probe=Mock(return_value="audio_media_unknown")
        from video_duration import VideoDurationError
        env=dict(ProgressCallback=object,Optional=__import__("typing").Optional,
                 Dict=dict,Any=object,LEGACY_FORMAT=LEGACY_FORMAT,COMMON_HEADERS={},
                 logger=logging.getLogger(__name__),time=NS(monotonic=Mock(side_effect=[1,3,3])),
                 runtime_events=events,inspect_local_audio=probe,shutil=shutil,
                 VideoDurationError=VideoDurationError)
        exec(compile(ast.Module(body=[fn],type_ignores=[]),"<download-evidence>","exec"),env)
        with TemporaryDirectory() as temp:
            root=Path(temp)
            path=root/"audio.mp4"
            path.write_bytes(b"sample")
            service=Mock()
            service._new_temp_dir.return_value=root
            service._completed_audio_files.return_value=[path]
            result=env[fn.name](service,"https://example.invalid/fixture")
            self.assertEqual(result,str(path))
            probe.assert_called_once_with(path)
            self.assertIn("audio_transfer | bytes=6 | elapsed=2.00s",events.report())
            self.assertIn("media_inspect | partial | audio_media_unknown",events.report())
            self.assertTrue(path.exists())
