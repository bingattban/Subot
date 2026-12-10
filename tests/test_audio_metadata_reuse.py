"""Regression tests for duration validation and job-scoped audio downloads."""
import ast
from copy import deepcopy
import logging
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from threading import RLock
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, MagicMock, patch
from video_duration import VideoDurationError, require_video_info, check_audio_duration, FFPROBE_TIMEOUT

from runtime_safety import RuntimeEvents
from smart_audio import LEGACY_FORMAT, smart_audio_enabled, smart_audio_format, audio_inventory_counts

ROOT=Path(__file__).resolve().parents[1]
URL="https://example.invalid/video"

class DurationTests(TestCase):
    def test_single_finished_video_only(self):
        for data in (None, {"_type":"playlist","duration":10},
                     {"entries":[],"duration":10}, {"live_status":"post_live","duration":10},
                     {"live_status":"is_upcoming","duration":10}):
            with self.subTest(data=data), self.assertRaises(VideoDurationError):
                require_video_info(data)
        self.assertEqual(require_video_info({"duration":18000,"live_status":"was_live"}),18000)

    @patch("video_duration.subprocess.check_output")
    def test_ffprobe_bounded_timeout_and_duration(self, probe):
        probe.return_value="18000\n"
        self.assertEqual(check_audio_duration("synthetic.wav"),18000)
        self.assertEqual(probe.call_args.kwargs["timeout"],FFPROBE_TIMEOUT)
        probe.side_effect=subprocess.TimeoutExpired("ffprobe",FFPROBE_TIMEOUT)
        with self.assertRaises(VideoDurationError):
            check_audio_duration("synthetic.wav")

class DownloadReuseTests(TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder=Path(tmp.name)/"audio"
        self.folder.mkdir()
        self.info={"duration":60,"formats":[{"format_id":"a"}],
                   "requested_formats":[{"format_id":"old"}]}
        self.job=Mock()
        self.job.get.return_value="job"
        self.ydl=MagicMock()
        self.client=self.ydl.return_value.__enter__.return_value
        self.client.extract_info.return_value={"duration":60,"formats":[{"format_id":"new"}]}
        tree=ast.parse((ROOT/"subtitle_service.py").read_text())
        service=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=="SubtitleService")
        names={"_download_using_job_metadata","_completed_audio_files","_smart_audio_options"}
        nodes=[n for n in service.body if isinstance(n,ast.FunctionDef) and n.name in names]
        self.events=RuntimeEvents()
        env={"runtime_events":self.events,"_CURRENT_JOB_ID":self.job,"yt_dlp":SimpleNamespace(YoutubeDL=self.ydl),
             "deepcopy":deepcopy,"require_video_info":require_video_info,
             "VideoDurationError":VideoDurationError,"logger":logging.getLogger(__name__),
             "shutil":shutil,"LEGACY_FORMAT":LEGACY_FORMAT,
             "smart_audio_enabled":smart_audio_enabled,"smart_audio_format":smart_audio_format,
             "audio_inventory_counts":audio_inventory_counts}
        cls=ast.ClassDef(name="Harness",bases=[],keywords=[],body=nodes,decorator_list=[])
        exec(compile(ast.fix_missing_locations(ast.Module(body=[cls],type_ignores=[])),"<download>","exec"),env)
        self.s=env["Harness"]()
        self.s._cache_lock=RLock()
        self.s._metadata={"job":{URL:self.info}}

    def run_download(self, opts=None):
        self.s._download_using_job_metadata(URL,{} if opts is None else opts,self.folder)

    def write_audio(self,info,download):
        (self.folder/"audio.m4a").write_bytes(b"synthetic")
        info["formats"].clear()

    def test_cached_metadata_reused_and_not_mutated(self):
        self.client.process_ie_result.side_effect=self.write_audio
        self.run_download()
        self.client.extract_info.assert_not_called()
        self.assertEqual(self.info["formats"],[{"format_id":"a"}])
        self.assertNotIn("requested_formats",self.client.process_ie_result.call_args.args[0])
        self.assertTrue((self.folder/"audio.m4a").exists())

    def test_stale_metadata_retries_cleanly(self):
        def process(info,download):
            if "old" not in info and info["formats"][0]["format_id"]=="a":
                (self.folder/"audio.part").write_bytes(b"partial")
                raise RuntimeError("expired")
            self.assertFalse((self.folder/"audio.part").exists())
            self.write_audio(info,download)
        self.client.process_ie_result.side_effect=process
        self.run_download()
        self.client.extract_info.assert_called_once_with(URL,download=False)
        self.assertEqual(self.client.process_ie_result.call_count,2)

    def test_no_job_extracts_once_and_validates(self):
        self.job.get.return_value=None
        self.client.process_ie_result.side_effect=self.write_audio
        self.run_download()
        self.client.extract_info.assert_called_once()
        self.client.process_ie_result.assert_called_once()

    def test_cached_overlimit_is_not_retried(self):
        self.info["duration"]=18001
        with self.assertRaises(VideoDurationError):
            self.run_download()
        self.client.extract_info.assert_not_called()
        self.client.process_ie_result.assert_not_called()

    def test_fresh_overlimit_rejected_before_download(self):
        self.job.get.return_value=None
        self.client.extract_info.return_value={"duration":18001}
        with self.assertRaises(VideoDurationError):
            self.run_download()
        self.client.process_ie_result.assert_not_called()

    def test_missing_output_retries_without_accepting_partial_file(self):
        self.client.process_ie_result.side_effect=[None,None]
        self.run_download()
        self.assertEqual(self.client.process_ie_result.call_count,2)
        self.assertEqual(self.s._completed_audio_files(self.folder),[])


    @staticmethod
    def audio_inventory():
        base = {"vcodec":"none","acodec":"opus","language":"en","protocol":"https",
                "has_drm":False,"asr":48000,"audio_channels":2}
        return {"duration":60,"formats":[
            dict(base,format_id="small",abr=120,filesize=750),
            dict(base,format_id="large",abr=160,filesize=1000)]}

    def test_smart_audio_disabled_preserves_original_options(self):
        self.s._metadata["job"][URL]=self.audio_inventory()
        self.client.process_ie_result.side_effect=self.write_audio
        opts={"format":LEGACY_FORMAT}
        with patch.dict(os.environ,{"SUBOT_SMART_AUDIO_ENABLED":"0"}):
            self.run_download(opts)
        self.ydl.assert_called_once_with(opts)
        self.client.extract_info.assert_not_called()

    def test_smart_audio_cached_inventory_uses_narrow_selector(self):
        info=self.audio_inventory()
        self.s._metadata["job"][URL]=info
        self.client.process_ie_result.side_effect=self.write_audio
        opts={"format":LEGACY_FORMAT}
        with patch.dict(os.environ,{"SUBOT_SMART_AUDIO_ENABLED":"1"}):
            self.run_download(opts)
        self.ydl.assert_called_once_with({"format":"small/"+LEGACY_FORMAT})
        self.client.extract_info.assert_not_called()
        self.assertEqual(opts,{"format":LEGACY_FORMAT})
        self.assertEqual(info,self.audio_inventory())

    def test_smart_audio_fresh_inventory_rebuilds_downloader(self):
        self.job.get.return_value=None
        self.client.extract_info.return_value=self.audio_inventory()
        self.client.process_ie_result.side_effect=self.write_audio
        opts={"format":LEGACY_FORMAT}
        with patch.dict(os.environ,{"SUBOT_SMART_AUDIO_ENABLED":"1"}):
            self.run_download(opts)
        self.assertEqual([call.args[0]["format"] for call in self.ydl.call_args_list],
                         [LEGACY_FORMAT,"small/"+LEGACY_FORMAT])
        self.client.extract_info.assert_called_once_with(URL,download=False)
        self.client.process_ie_result.assert_called_once()
        self.assertEqual(opts,{"format":LEGACY_FORMAT})

    def test_report_records_selector_decisions_without_format_ids(self):
        info = self.audio_inventory()
        opts = {"format": LEGACY_FORMAT}
        with patch.dict(os.environ, {"SUBOT_SMART_AUDIO_ENABLED":"0"}):
            self.assertIs(self.s._smart_audio_options(info, opts), opts)
        with patch.dict(os.environ, {"SUBOT_SMART_AUDIO_ENABLED":"1"}):
            self.assertIs(self.s._smart_audio_options({}, opts), opts)
            custom = {"format":"private-format"}
            self.assertIs(self.s._smart_audio_options(info, custom), custom)
            self.assertEqual(self.s._smart_audio_options(info, opts)["format"],
                             "small/"+LEGACY_FORMAT)
        report = self.events.report()
        self.assertIn("audio_selector_disabled | independent=2 combined=0 unknown=0", report)
        self.assertIn("metadata | partial | audio_selector_legacy", report)
        self.assertIn("audio_selector_unchanged | independent=2 combined=0 unknown=0", report)
        self.assertIn("audio_selector_smart | independent=2 combined=0 unknown=0", report)
        self.assertNotIn("private-format", report)
        self.assertNotIn("small", report)
