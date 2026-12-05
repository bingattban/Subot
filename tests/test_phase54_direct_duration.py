"""Unknown-duration direct-file metadata and bounded local verification."""
import ast
from copy import deepcopy
import logging
from pathlib import Path
import shutil
import tempfile
import time
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, Mock, patch
from video_duration import (direct_probe_metadata, DIRECT_PROBE_MAX_BYTES,
                            DIRECT_PROBE_RESERVE_BYTES, VideoDurationError,
                            require_duration)
from runtime_safety import public_url_syntax

URL = "https://example.invalid/media.mp4"
BASE = {"extractor_key":"Generic","duration":None,"url":URL,
        "protocol":"https","ext":"mp4"}
FMT = {"url":URL,"protocol":"https","ext":"mp4","filesize":16,"format_id":"direct"}

class DirectMetadataTests(TestCase):
    def test_exact_size_in_only_format_and_no_mutation(self):
        info=dict(BASE,formats=[dict(FMT)])
        snapshot=deepcopy(info)
        selected=direct_probe_metadata(info)
        self.assertEqual(selected["filesize"],16)
        self.assertEqual(info,snapshot)
        self.assertEqual(direct_probe_metadata(dict(BASE,filesize=16))["filesize"],16)

    def test_unknown_conflicting_adaptive_and_multiple_formats_rejected(self):
        for info in (
            dict(BASE,filesize_approx=16),
            dict(BASE,formats=[dict(FMT),dict(FMT)]),
            dict(BASE,filesize=17,formats=[FMT]),
            dict(BASE,formats=[dict(FMT,url="https://other.invalid/a")]),
            dict(BASE,formats=[dict(FMT,fragments=[])]),
            dict(BASE,formats=[dict(FMT,has_drm=True)]),
            dict(BASE,filesize=16,protocol="m3u8_native"),
            dict(BASE,filesize=True),
            dict(BASE,filesize=16,entries=[]),
            dict(BASE,filesize=16,live_status="is_live"),
            dict(BASE,filesize=16,duration=18001),
            dict(BASE,filesize=16,extractor_key="Other")):
            with self.subTest(info=info):
                self.assertIsNone(direct_probe_metadata(info))

class DirectProbeTests(TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder=Path(temp.name)/"probe"
        root=Path(__file__).resolve().parents[1]
        tree=ast.parse((root/"subtitle_service.py").read_text())
        service=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=="SubtitleService")
        fn=next(n for n in service.body if isinstance(n,ast.FunctionDef) and n.name=="_probe_finite_direct_media")
        self.ydl=MagicMock()
        self.client=self.ydl.return_value.__enter__.return_value
        self.probe=Mock(return_value=60)
        env={"time":time,"direct_probe_metadata":direct_probe_metadata,
             "public_url_syntax":public_url_syntax,"DIRECT_PROBE_MAX_BYTES":DIRECT_PROBE_MAX_BYTES,
             "DIRECT_PROBE_RESERVE_BYTES":DIRECT_PROBE_RESERVE_BYTES,
             "VideoDurationError":VideoDurationError,"shutil":shutil,"deepcopy":deepcopy,
             "logger":logging.getLogger("direct_probe_test"),"COMMON_HEADERS":{},
             "yt_dlp":SimpleNamespace(YoutubeDL=self.ydl),"check_audio_duration":self.probe}
        exec(compile(ast.Module(body=[fn],type_ignores=[]),"<direct-probe>","exec"),env)
        self.run_probe=env["_probe_finite_direct_media"]
        self.service=SimpleNamespace(_new_temp_dir=self.new_folder)

    def new_folder(self,name):
        self.folder.mkdir()
        return self.folder

    def test_verified_file_reuses_metadata_and_checks_exact_size(self):
        info=dict(BASE,formats=[dict(FMT)])
        self.client.process_ie_result.side_effect=lambda *a,**k:(self.folder/"media.mp4").write_bytes(b"x"*16)
        with patch("shutil.disk_usage",return_value=SimpleNamespace(free=DIRECT_PROBE_RESERVE_BYTES+16)):
            path,duration=self.run_probe(self.service,URL,info)
        self.assertEqual(duration,60)
        self.assertEqual(Path(path),self.folder/"media.mp4")
        self.client.extract_info.assert_not_called()
        self.client.download.assert_not_called()
        self.assertEqual(self.client.process_ie_result.call_args.args[0]["filesize"],16)
        self.assertEqual(self.ydl.call_args.args[0]["max_filesize"],16)
        self.assertNotIn("filesize",info)
        self.probe.assert_called_once()

    def test_incomplete_file_is_removed_before_probe(self):
        self.client.process_ie_result.side_effect=lambda *a,**k:(self.folder/"media.mp4").write_bytes(b"x")
        with patch("shutil.disk_usage",return_value=SimpleNamespace(free=DIRECT_PROBE_RESERVE_BYTES+16)):
            with self.assertRaises(VideoDurationError) as err:
                self.run_probe(self.service,URL,dict(BASE,filesize=16))
        self.assertEqual(err.exception.reason,"duration_incomplete_file")
        self.assertFalse(self.folder.exists())
        self.probe.assert_not_called()

    def test_size_disk_and_private_address_rejected_without_download(self):
        with self.assertRaises(VideoDurationError):
            self.run_probe(self.service,URL,dict(BASE,filesize=DIRECT_PROBE_MAX_BYTES+1))
        with patch("shutil.disk_usage",return_value=SimpleNamespace(free=16)):
            with self.assertRaises(VideoDurationError):
                self.run_probe(self.service,URL,dict(BASE,filesize=16))
        self.assertFalse(self.folder.exists())
        self.assertIsNone(self.run_probe(self.service,URL,dict(BASE,filesize=16,url="http://127.0.0.1/a.mp4")))
        self.ydl.assert_not_called()

    def test_actual_overlimit_duration_remains_blocked_and_cleans_up(self):
        self.client.process_ie_result.side_effect=lambda *a,**k:(self.folder/"media.mp4").write_bytes(b"x"*16)
        self.probe.side_effect=lambda _:require_duration(18001)
        with patch("shutil.disk_usage",return_value=SimpleNamespace(free=DIRECT_PROBE_RESERVE_BYTES+16)):
            with self.assertRaises(VideoDurationError) as err:
                self.run_probe(self.service,URL,dict(BASE,filesize=16))
        self.assertEqual(err.exception.reason,"duration_over_limit")
        self.assertFalse(self.folder.exists())
