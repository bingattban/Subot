"""Caption inventory qualification without loading models or contacting sites."""
import ast
from copy import deepcopy
import logging
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import List, Optional
from unittest import TestCase
from unittest.mock import MagicMock, Mock, patch

from runtime_safety import RuntimeEvents
from video_duration import require_video_info, VideoDurationError

ROOT = Path(__file__).resolve().parents[1]


class CaptionQualificationTests(TestCase):
    def setUp(self):
        tree = ast.parse((ROOT / "subtitle_service.py").read_text(encoding="utf-8"))
        service = next(n for n in tree.body if isinstance(n, ast.ClassDef)
                       and n.name == "SubtitleService")
        nodes = [n for n in service.body if isinstance(n, ast.FunctionDef)
                 and n.name in {"_qualified_caption_languages", "_qualified_caption_info",
                                "_download_subtitles", "_convert_subtitle_to_srt"}]
        self.events = RuntimeEvents()
        self.ydl = MagicMock()
        self.client = self.ydl.return_value.__enter__.return_value
        env = dict(require_video_info=require_video_info, deepcopy=deepcopy, re=re,
                   runtime_events=self.events, yt_dlp=SimpleNamespace(YoutubeDL=self.ydl),
                   logger=logging.getLogger(__name__), shutil=shutil, Path=Path,
                   List=List, Optional=Optional, COMMON_HEADERS={}, subprocess=subprocess)
        cls = ast.ClassDef(name="Harness", bases=[], keywords=[], body=nodes, decorator_list=[])
        exec(compile(ast.fix_missing_locations(ast.Module(body=[cls], type_ignores=[])),
                     "<caption>", "exec"), env)
        env["SubtitleService"] = env["Harness"]
        self.s = env["Harness"]()
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name) / "subtitles"
        def new_folder(*args):
            self.folder.mkdir()
            return self.folder
        self.s._new_temp_dir = Mock(side_effect=new_folder)
        self.s._extract_video_metadata = Mock()
        self.s._parse_srt_blocks = Mock(return_value=[("timing", ["text"])])
        self.convert = self.s._convert_subtitle_to_srt
        self.s._convert_subtitle_to_srt = Mock()

    def test_mixed_inventory_is_filtered_without_mutating_metadata(self):
        info = {"duration": 60, "subtitles": {
            "ru": [{"ext":"vtt","url":"https://example.invalid/caption"},
                   {"ext":"ru.Ru AUTO"}, {"ext":"json3"}, {"ext":[]}, None],
            "ru-RU": [{"ext":"srt"}]},
            "automatic_captions":{"ru":[{"ext":"srt"}]},
            "requested_subtitles":{"ru":{"ext":"unsafe"}}}
        original = deepcopy(info)
        selected = self.s._qualified_caption_info(info, ["ru"], True, False)
        self.assertEqual(selected["subtitles"], {"ru":[info["subtitles"]["ru"][0]]})
        self.assertEqual(selected["automatic_captions"], {})
        self.assertNotIn("requested_subtitles", selected)
        self.assertEqual(info, original)

    def test_unqualified_tracks_do_not_reach_downloader(self):
        for key, ext in (("ru.Ru AUTO","srt"), ("all","srt"), ("ru","ru.Ru AUTO"),
                         ("ru","json3"), ("ru","../srt")):
            with self.subTest(key=key, ext=ext):
                self.s._extract_video_metadata.return_value = {
                    "duration":60,"subtitles":{key:[{"ext":ext}]}}
                self.assertIsNone(self.s._download_subtitles("https://example.invalid/video",[key]))
        self.ydl.assert_not_called()
        self.s._new_temp_dir.assert_not_called()
        self.assertIn("caption_format_unqualified",self.events.report())
        self.assertNotIn("ru.Ru AUTO",self.events.report())

    def test_download_uses_only_filtered_fresh_inventory(self):
        self.s._extract_video_metadata.return_value = {
            "duration":60,"automatic_captions":{"ru-RU":[{"ext":"vtt"},{"ext":"unsafe"}]}}
        def process(info, download):
            self.assertTrue(download)
            self.assertEqual(info["automatic_captions"],{"ru-RU":[{"ext":"vtt"}]})
            (self.folder/"caption.srt").write_text("synthetic",encoding="utf-8")
        self.client.process_ie_result.side_effect = process
        self.assertEqual(self.s._download_subtitles("https://example.invalid/video",["ru-RU"],False,True),
                         str(self.folder/"caption.srt"))
        opts = self.ydl.call_args.args[0]
        self.assertEqual(opts["subtitlesformat"],"srt/vtt/ass/ssa/ttml")
        self.assertEqual(opts["subtitleslangs"],[re.escape("ru-RU")])
        self.assertTrue(opts["skip_download"])
        self.assertFalse(opts["writesubtitles"])
        self.assertTrue(opts["writeautomaticsub"])
        self.client.download.assert_not_called()
        self.client.process_ie_result.assert_called_once()

    def test_duration_policy_retained(self):
        with self.assertRaises(VideoDurationError):
            self.s._qualified_caption_info({"duration":18001,"subtitles":{"en":[{"ext":"srt"}]}},
                                           ["en"],True,False)
        self.ydl.assert_not_called()

    def test_impossible_language_keys_skip_metadata_entirely(self):
        for keys in ([], ["all"], ["ru.Ru AUTO"], ["../private"], [None]):
            with self.subTest(keys=keys):
                self.assertIsNone(self.s._download_subtitles("https://example.invalid/video",keys))
        self.assertIsNone(self.s._download_subtitles("https://example.invalid/video",["en"],False,False))
        self.s._extract_video_metadata.assert_not_called()
        self.ydl.assert_not_called()
        self.s._new_temp_dir.assert_not_called()

    def test_mixed_language_keys_still_refresh_valid_tracks(self):
        self.s._extract_video_metadata.return_value = {
            "duration":60,"subtitles":{"en":[{"ext":"srt"}],"all":[{"ext":"srt"}]}}
        self.assertIsNone(self.s._download_subtitles("https://example.invalid/video",["all","en"]))
        self.s._extract_video_metadata.assert_called_once()
        selected = self.client.process_ie_result.call_args.args[0]
        self.assertEqual(selected["subtitles"],{"en":[{"ext":"srt"}]})

    def test_conversion_timeout_does_not_accept_partial_output(self):
        self.folder.mkdir()
        source = self.folder/"caption.vtt"
        source.write_text("synthetic",encoding="utf-8")
        source.with_suffix(".srt").write_text("partial",encoding="utf-8")
        with patch("subprocess.run",side_effect=subprocess.TimeoutExpired("private",120)) as run:
            with self.assertLogs(level="WARNING") as logs:
                self.assertIsNone(self.convert(source))
            self.assertEqual(run.call_args.kwargs["timeout"],120)
            self.assertIn("-nostdin",run.call_args.args[0])
            self.assertNotIn("private"," ".join(logs.output))
