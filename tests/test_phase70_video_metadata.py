"""Exercise the common metadata contract and actual service methods offline."""
import ast
from pathlib import Path
from types import SimpleNamespace
from threading import Lock
from unittest import TestCase
from unittest.mock import Mock
import logging
from video_duration import (require_duration, require_video_info, VideoDurationError,
                            direct_probe_metadata, missing_duration)
from video_selection import candidate_from_info

URL = "https://example.com/fixture.mp4"
INFO = {"id":"fixture","extractor_key":"Generic","duration":60,"title":"Fixture",
        "url":URL,"ext":"mp4","protocol":"https","filesize":16}


class VideoMetadataTests(TestCase):
    def setUp(self):
        root=Path(__file__).resolve().parents[1]
        tree=ast.parse((root/"subtitle_service.py").read_text())
        service=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=="SubtitleService")
        methods=[n for n in service.body if isinstance(n,ast.FunctionDef)
                 and n.name in {"_get_full_video_info","get_video_info","_check_selected_identity"}]
        env={"require_duration":require_duration,"require_video_info":require_video_info,
             "missing_duration":missing_duration,"VideoDurationError":VideoDurationError,
             "candidate_from_info":candidate_from_info,"_CURRENT_JOB_ID":SimpleNamespace(get=lambda:"job"),
             "runtime_events":Mock(),"logger":logging.getLogger(__name__),
             "NoVideoMetadata":type("NoVideoMetadata",(Exception,),{})}
        cls=ast.ClassDef(name="Harness",bases=[],keywords=[],body=methods,decorator_list=[])
        exec(compile(ast.fix_missing_locations(ast.Module(body=[cls],type_ignores=[])),"<metadata>","exec"),env)
        self.service=env["Harness"]()
        self.service._cache_lock=Lock()
        self.service._metadata={}
        self.service._extract_video_metadata=Mock()
        self.service._probe_finite_direct_media=Mock(return_value=("local.mp4",60.5))
        self.service._normalize_url=lambda url:url
        self.service._browser_candidates=Mock()

    def reset(self, **changes):
        self.service._metadata.clear()
        self.service._extract_video_metadata.return_value=dict(INFO,**changes)
        self.service._probe_finite_direct_media.reset_mock()

    def test_numeric_text_duration_is_normalized_without_probe(self):
        self.reset(duration="60.5")
        result=self.service.get_video_info(URL)
        self.assertEqual(result["duration"],60.5)
        self.assertEqual(self.service._get_full_video_info(URL)["duration"],60.5)
        self.assertEqual(self.service._extract_video_metadata.return_value["duration"],"60.5")
        self.service._probe_finite_direct_media.assert_not_called()

    def test_missing_duration_can_use_existing_bounded_local_probe(self):
        for value in (None,0,0.0,"","  ","0","0.0"):
            with self.subTest(value=value):
                self.reset(duration=value)
                self.assertIsNotNone(direct_probe_metadata(dict(INFO,duration=value)))
                self.assertEqual(self.service.get_video_info(URL)["duration"],60.5)
                self.service._probe_finite_direct_media.assert_called_once()
                self.assertEqual(self.service._get_full_video_info(URL)["_subot_local_media"],"local.mp4")

    def test_invalid_and_overlimit_values_do_not_trigger_probe(self):
        for value in (True,False,-1,"garbage",float("nan"),float("inf"),18001,"18001"):
            with self.subTest(value=value):
                self.reset(duration=value)
                self.assertIsNone(direct_probe_metadata(dict(INFO,duration=value)))
                with self.assertRaises(VideoDurationError):
                    self.service.get_video_info(URL)
                self.service._probe_finite_direct_media.assert_not_called()

    def test_shared_eligibility_refuses_restricted_live_and_playlist(self):
        for changes in ({"has_drm":True},{"availability":"needs_auth"},{"availability":"private"},
                        {"availability":"premium_only"},{"availability":"subscriber_only"},
                        {"is_live":True},{"entries":[]}):
            for value in (None,60):
                with self.subTest(changes=changes,value=value):
                    self.reset(duration=value,**changes)
                    info=self.service._extract_video_metadata.return_value
                    self.assertIsNone(candidate_from_info(info,URL))
                    self.assertIsNone(direct_probe_metadata(info))
                    with self.assertRaises(VideoDurationError):
                        self.service.get_video_info(URL)
                    self.service._probe_finite_direct_media.assert_not_called()
        self.service._browser_candidates.assert_not_called()

    def test_selected_identity_and_exact_limit_preserved(self):
        self.reset(duration="18000")
        item=candidate_from_info(self.service._extract_video_metadata.return_value,URL)
        self.assertEqual(self.service.get_video_info(URL,expected_identity=item.identity)["duration"],18000)
        self.reset(id="changed",duration=60)
        with self.assertRaises(VideoDurationError):
            self.service.get_video_info(URL,expected_identity=item.identity)
        self.service._probe_finite_direct_media.assert_not_called()
