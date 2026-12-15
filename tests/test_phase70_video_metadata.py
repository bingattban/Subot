"""Exercise the common metadata contract and actual service methods offline."""
import ast
from pathlib import Path
from types import SimpleNamespace
from threading import Lock
from unittest import TestCase
from unittest.mock import Mock, MagicMock
import logging
import time
import re
from urllib.error import HTTPError
from video_duration import (require_duration, require_video_info, VideoDurationError,
                            direct_probe_metadata, missing_duration)
from video_selection import candidate_from_info
from media_resolver import DiscoveryRequest, DiscoveryStatus, resolve_primary
from subtitle_discovery import InventoryFailure, collect_primary_captions

URL = "https://example.com/fixture.mp4"
INFO = {"id":"fixture","extractor_key":"Generic","duration":60,"title":"Fixture",
        "url":URL,"ext":"mp4","protocol":"https","filesize":16}


class VideoMetadataTests(TestCase):
    def setUp(self):
        root=Path(__file__).resolve().parents[1]
        tree=ast.parse((root/"subtitle_service.py").read_text())
        service=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=="SubtitleService")
        methods=[n for n in service.body if isinstance(n,ast.FunctionDef)
                 and n.name in {"_get_full_video_info","get_video_info","_check_selected_identity","discover_primary_media","_extract_video_metadata","inventory_primary_subtitles"}]
        env={"require_duration":require_duration,"require_video_info":require_video_info,
             "missing_duration":missing_duration,"VideoDurationError":VideoDurationError,
             "candidate_from_info":candidate_from_info,"_CURRENT_JOB_ID":SimpleNamespace(get=lambda:"job"),
             "runtime_events":Mock(),"logger":logging.getLogger(__name__),
             "NoVideoMetadata":type("NoVideoMetadata",(Exception,),{}),
             "DiscoveryRequest":DiscoveryRequest,"resolve_primary":resolve_primary,"re":re,
             "yt_dlp":SimpleNamespace(YoutubeDL=MagicMock()),"time":time,"COMMON_HEADERS":{},
             "InventoryFailure":InventoryFailure,"collect_primary_captions":collect_primary_captions}
        cls=ast.ClassDef(name="Harness",bases=[],keywords=[],body=methods,decorator_list=[])
        exec(compile(ast.fix_missing_locations(ast.Module(body=[cls],type_ignores=[])),"<metadata>","exec"),env)
        self.no_metadata=env["NoVideoMetadata"]
        self.extractor=env["yt_dlp"].YoutubeDL.return_value.__enter__.return_value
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

    def test_facade_reuses_existing_job_cache_without_changing_legacy_api(self):
        self.reset()
        first=self.service.discover_primary_media(URL)
        self.assertIs(first.status,DiscoveryStatus.PRIMARY)
        second=self.service.discover_primary_media(URL,expected_identity=first.candidate.identity)
        self.assertIs(second.status,DiscoveryStatus.PRIMARY)
        self.assertEqual(second.candidate.identity,first.candidate.identity)
        self.assertEqual(self.service.get_video_info(URL),{"title":"Fixture","duration":60})
        self.service._extract_video_metadata.assert_called_once_with(URL)
        self.service._browser_candidates.assert_not_called()

    def test_facade_preserves_direct_probe_and_selected_identity(self):
        self.reset(duration=None)
        result=self.service.discover_primary_media(URL)
        self.assertIs(result.status,DiscoveryStatus.PRIMARY)
        self.assertEqual(result.candidate.seconds,60.5)
        self.service._probe_finite_direct_media.assert_called_once()
        self.reset(id="changed")
        changed=self.service.discover_primary_media(URL,expected_identity=result.candidate.identity)
        self.assertIs(changed.status,DiscoveryStatus.BLOCKED)
        self.service._browser_candidates.assert_not_called()

    def test_facade_maps_only_explicit_no_metadata_to_empty(self):
        self.service._extract_video_metadata.side_effect=self.no_metadata("fixture")
        self.assertIs(self.service.discover_primary_media(URL).status,DiscoveryStatus.EMPTY)
        self.service._extract_video_metadata.side_effect=RuntimeError("fixture")
        self.assertIs(self.service.discover_primary_media(URL).status,DiscoveryStatus.FAILED)
        self.service._browser_candidates.assert_not_called()

    def test_explicit_refresh_revalidates_identity_and_replaces_cache(self):
        self.reset()
        first=self.service.discover_primary_media(URL)
        self.service._extract_video_metadata.return_value=dict(INFO,duration=75,title="Updated")
        refreshed=self.service.discover_primary_media(
            URL,expected_identity=first.candidate.identity,refresh=True)
        self.assertIs(refreshed.status,DiscoveryStatus.PRIMARY)
        self.assertEqual(refreshed.candidate.identity,first.candidate.identity)
        self.assertEqual(refreshed.candidate.seconds,75)
        self.assertEqual(self.service.get_video_info(URL),{"title":"Updated","duration":75})
        self.assertEqual(self.service._extract_video_metadata.call_count,2)

    def test_refresh_identity_conflict_evicts_stale_entry(self):
        self.reset()
        first=self.service.discover_primary_media(URL)
        self.service._extract_video_metadata.return_value=dict(INFO,id="changed")
        refreshed=self.service.discover_primary_media(
            URL,expected_identity=first.candidate.identity,refresh=True)
        self.assertIs(refreshed.status,DiscoveryStatus.BLOCKED)
        self.assertNotIn(URL,self.service._metadata.get("job",{}))
        self.service._probe_finite_direct_media.assert_not_called()
        self.service._browser_candidates.assert_not_called()

    def test_refresh_refusal_evicts_stale_entry_without_fallback(self):
        self.reset()
        first=self.service.discover_primary_media(URL)
        self.service._extract_video_metadata.side_effect=HTTPError(URL,403,"fixture",{},None)
        refreshed=self.service.discover_primary_media(
            URL,expected_identity=first.candidate.identity,refresh=True)
        self.assertIs(refreshed.status,DiscoveryStatus.REFUSED)
        self.assertNotIn(URL,self.service._metadata.get("job",{}))
        self.service._browser_candidates.assert_not_called()

    def test_refresh_empty_and_invalid_duration_do_not_restore_cache(self):
        for error,changes in ((self.no_metadata("fixture"),{}),(None,{"duration":18001})):
            with self.subTest(error=error,changes=changes):
                self.service._extract_video_metadata.side_effect=None
                self.reset()
                first=self.service.discover_primary_media(URL)
                self.service._extract_video_metadata.return_value=dict(INFO,**changes)
                self.service._extract_video_metadata.side_effect=error
                refreshed=self.service.discover_primary_media(
                    URL,expected_identity=first.candidate.identity,refresh=True)
                self.assertIs(refreshed.status,DiscoveryStatus.BLOCKED)
                self.assertNotIn(URL,self.service._metadata.get("job",{}))
        self.service._browser_candidates.assert_not_called()

    def test_refresh_requires_identity_and_boolean_flag_before_extraction(self):
        self.reset()
        for refresh,identity in ((True,None),(1,None),("yes",None)):
            with self.assertRaisesRegex(ValueError,"^invalid_metadata_refresh$"):
                self.service.discover_primary_media(URL,expected_identity=identity,refresh=refresh)
        with self.assertRaisesRegex(ValueError,"^invalid_metadata_refresh$"):
            self.service._get_full_video_info(URL,refresh=True)
        self.service._extract_video_metadata.assert_not_called()

    def test_cancelled_refresh_does_not_start_or_discard_cache(self):
        self.reset()
        first=self.service.discover_primary_media(URL)
        result=self.service.discover_primary_media(
            URL,expected_identity=first.candidate.identity,refresh=True,cancelled=lambda:True)
        self.assertIs(result.status,DiscoveryStatus.CANCELLED)
        self.assertIn(URL,self.service._metadata["job"])
        self.service._extract_video_metadata.assert_called_once_with(URL)

    def test_real_extractor_empty_is_recoverable_but_malformed_is_terminal(self):
        # Execute the actual service method with a mocked yt-dlp context.
        del self.service._extract_video_metadata
        for value in ({}, [], False, 0, "fixture"):
            with self.subTest(value=value):
                self.extractor.extract_info.return_value=value
                result=self.service.discover_primary_media(URL)
                self.assertIs(result.status,DiscoveryStatus.FAILED)
                self.assertIsNone(self.service.get_video_info(URL))
                self.assertNotIn(URL,self.service._metadata.get("job",{}))
        self.service._browser_candidates.assert_not_called()
        self.extractor.extract_info.return_value=None
        self.assertIs(self.service.discover_primary_media(URL).status,DiscoveryStatus.EMPTY)
        self.service._browser_candidates.return_value=()
        self.assertIsNone(self.service.get_video_info(URL))
        self.service._browser_candidates.assert_called_once_with(URL)

    def test_real_extractor_valid_primary_unchanged_and_reused(self):
        del self.service._extract_video_metadata
        self.extractor.extract_info.return_value=dict(INFO)
        first=self.service.discover_primary_media(URL)
        self.assertIs(first.status,DiscoveryStatus.PRIMARY)
        self.assertEqual(self.service.get_video_info(URL),{"title":"Fixture","duration":60})
        self.extractor.extract_info.assert_called_once_with(URL,download=False)
        self.service._browser_candidates.assert_not_called()

    def test_primary_caption_inventory_uses_existing_job_cache_only(self):
        self.reset(subtitles={"en":[{"ext":"srt","url":URL}]},
                   automatic_captions={"ar":[{"ext":"vtt","url":URL}]})
        first=self.service.discover_primary_media(URL)
        inventory=self.service.inventory_primary_subtitles(URL,first.candidate.identity)
        self.assertEqual([row.language.group for row in inventory.tracks],["ar","en"])
        self.service._extract_video_metadata.assert_called_once_with(URL)
        self.service._browser_candidates.assert_not_called()

    def test_primary_caption_inventory_missing_cache_or_changed_identity(self):
        self.reset()
        identity=candidate_from_info(INFO,URL).identity
        with self.assertRaisesRegex(InventoryFailure,"^caption_inventory_missing$"):
            self.service.inventory_primary_subtitles(URL,identity)
        self.service._extract_video_metadata.assert_not_called()
        self.service.discover_primary_media(URL)
        with self.assertRaisesRegex(InventoryFailure,"^caption_inventory_identity$"):
            self.service.inventory_primary_subtitles(URL,"a"*64)
        self.service._extract_video_metadata.assert_called_once_with(URL)

    def test_primary_caption_inventory_cancelled_before_read(self):
        self.reset()
        identity=candidate_from_info(INFO,URL).identity
        with self.assertRaisesRegex(InventoryFailure,"^caption_inventory_cancelled$"):
            self.service.inventory_primary_subtitles(URL,identity,cancelled=lambda:True)
        self.service._extract_video_metadata.assert_not_called()
