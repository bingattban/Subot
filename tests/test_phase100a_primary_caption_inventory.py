"""Synthetic primary metadata; no provider, download, inference or Telegram."""
from unittest import TestCase
from unittest.mock import Mock

from language_policy import STRICT_POLICY, STRICT_PRIORITY
from media_contracts import CandidateKind, SourceStatus
from media_resolver import DiscoveryRequest
from subtitle_discovery import (InventoryFailure, MAX_TRACK_KEYS, MAX_TRACK_ROWS,
                                collect_primary_captions, revalidate_primary_caption)
from video_duration import VideoDurationError
from video_selection import candidate_from_info
from runtime_safety import FINGERPRINT_FILES
from tools.publish_space import MANAGED

URL = "https://media.example.com/watch?token=fixture-private"
INFO = {"id": "fixture-video", "extractor_key": "Generic", "duration": 60}


def track(ext="vtt", **fields):
    return {"ext": ext, "url": "https://media.example.com/caption?token=fixture-private", **fields}


class PrimaryCaptionInventoryTests(TestCase):
    def setUp(self):
        self.request = DiscoveryRequest("fixture-job", URL, candidate_from_info(INFO, URL).identity)

    def collect(self, **fields):
        return collect_primary_captions(self.request, dict(INFO, **fields),
                                        current_job_id="fixture-job")

    def test_every_language_rank_before_source_kind(self):
        manual = {tag: [track()] for tag in ("pt", "fil", "ja", "ko", "zh-Hant-TW",
                                             "ru", "es", "de", "fr")}
        result = self.collect(subtitles=manual, automatic_captions={"en": [track()], "ar": [track()]})
        self.assertEqual(tuple(row.language.group for row in result.tracks), STRICT_PRIORITY)
        self.assertIs(result.tracks[0].kind, CandidateKind.AUTOMATIC)
        self.assertIs(result.tracks[2].kind, CandidateKind.UNKNOWN)
        self.assertEqual(result.tracks[6].language.script, "Hant")
        self.assertEqual(result.tracks[6].language.region, "TW")
        self.assertIs(result.status, SourceStatus.PARTIAL)
        self.assertEqual(result.policy, STRICT_POLICY)

    def test_exact_keys_and_distinct_formats_rows_and_sources(self):
        result = self.collect(subtitles={"ar-SA": [track("vtt"), track("srt"), track("srt")]},
                              automatic_captions={"ar-SA": [track("vtt")]})
        self.assertEqual(len(result.tracks), 4)
        self.assertEqual({row.track_key for row in result.tracks}, {"ar-SA"})
        manual = [row for row in result.tracks if row.source == "subtitles"]
        self.assertEqual([(row.format.value, row.row_index) for row in manual],
                         [("srt", 1), ("srt", 2), ("vtt", 0)])
        self.assertEqual(result.observed_sources, ("subtitles", "automatic_captions"))

    def test_order_independent_of_metadata_dictionary_order(self):
        a = {"fr": [track()], "ar": [track()], "en": [track()]}
        self.assertEqual(self.collect(subtitles=a), self.collect(subtitles=dict(reversed(tuple(a.items())))))

    def test_unknown_and_unsafe_keys_and_formats_not_invented(self):
        result = self.collect(subtitles={"all": [track()], ".*": [track()], "und": [track()],
                                         "ar--SA": [track()], "qqq": [track()],
                                         "en": [track("json3"), track("VTT"), track("srt")]})
        self.assertEqual([(row.track_key, row.format.value) for row in result.tracks], [("en", "srt")])
        self.assertEqual(result.skipped, 7)

    def test_protected_unsafe_and_inline_declarations(self):
        result = self.collect(subtitles={"ar": [track(has_drm=True), track(availability="needs_auth"),
             track(url="http://127.0.0.1/a"), track(url="https://user:pass@media.example.com/a"),
             {"ext": "vtt"}, {"ext": "vtt", "data": "WEBVTT"}]})
        self.assertEqual(len(result.tracks), 1)
        self.assertEqual(result.tracks[0].row_index, 5)
        self.assertEqual(result.skipped, 5)

    def test_missing_or_malformed_sources_are_never_complete(self):
        for fields in ({}, {"subtitles": {}, "automatic_captions": {}},
                       {"subtitles": [], "automatic_captions": {"en": "bad"}}):
            with self.subTest(fields=fields):
                result = self.collect(**fields)
                self.assertEqual(result.tracks, ())
                self.assertIs(result.status, SourceStatus.PARTIAL)

    def test_no_context_or_changed_identity_and_duration(self):
        for request, job in ((DiscoveryRequest("fixture-job", URL), "fixture-job"),
                             (self.request, "other")):
            with self.assertRaisesRegex(InventoryFailure, "^caption_inventory_context$"):
                collect_primary_captions(request, INFO, current_job_id=job)
        with self.assertRaisesRegex(InventoryFailure, "^caption_inventory_identity$"):
            self.collect(id="different")
        for fields in ({"duration": None}, {"duration": 18001}, {"is_live": True}, {"has_drm": True}):
            with self.assertRaises(VideoDurationError):
                self.collect(**fields)

    def test_limits_do_not_return_truncated_ranked_inventory(self):
        for fields in ({"subtitles": {str(i): [] for i in range(MAX_TRACK_KEYS+1)}},
                       {"subtitles": {"en": [track()] * MAX_TRACK_ROWS},
                        "automatic_captions": {"ar": [track()]}}):
            with self.assertRaisesRegex(InventoryFailure, "^caption_inventory_limit$"):
                self.collect(**fields)

    def test_cancel_before_or_during_scan(self):
        for cancelled in (lambda: True, Mock(side_effect=[False, False, True])):
            with self.assertRaisesRegex(InventoryFailure, "^caption_inventory_cancelled$"):
                collect_primary_captions(self.request, dict(INFO, subtitles={"ar": [track()]}),
                                         current_job_id="fixture-job", cancelled=cancelled)

    def test_diagnostics_no_urls_keys_or_inline_text_and_manifests(self):
        result = self.collect(subtitles={"ar-SA": [{"ext": "srt", "data": "fixture-private"}]})
        for value in (repr(result), repr(result.tracks[0]), str(result.diagnostic_fields()),
                      str(result.tracks[0].diagnostic_fields())):
            for secret in ("fixture-private", "fixture-job", "ar-SA", "https://"):
                self.assertNotIn(secret, value)
        self.assertIn("subtitle_discovery.py", FINGERPRINT_FILES)
        self.assertIn("subtitle_discovery.py", MANAGED)


    def test_exact_revalidation_preserves_source_key_row_and_format(self):
        info = dict(INFO, subtitles={"ar-SA": [track("vtt"), track("srt")]},
                    automatic_captions={"ar-SA": [track("srt")]})
        inventory = collect_primary_captions(self.request, info, current_job_id="fixture-job")
        selected = next(row for row in inventory.tracks
                        if row.source == "subtitles" and row.format.value == "srt")
        result = revalidate_primary_caption(inventory, selected, info,
                                            current_job_id="fixture-job")
        self.assertEqual(result.track, selected)
        self.assertEqual(result.url, info["subtitles"]["ar-SA"][1]["url"])
        self.assertEqual(result.track.row_index, 1)
        for value in (repr(result), repr(selected), str(result.diagnostic_fields())):
            self.assertNotIn("fixture-private", value)
            self.assertNotIn("https://", value)

    def test_exact_revalidation_rejects_refresh_changes(self):
        original = dict(INFO, subtitles={"ar": [track("srt"), track("vtt")]})
        inventory = collect_primary_captions(self.request, original, current_job_id="fixture-job")
        selected = inventory.tracks[0]
        for fresh in (dict(original, duration=61),
                      dict(original, subtitles={"ar": [track("vtt"), track("srt")]}),
                      dict(original, subtitles={"ar": [track("srt", url="https://media.example.com/changed")]}),
                      dict(original, subtitles={"ar": [track("srt", http_headers={"Referer": URL})]})):
            with self.subTest(fresh=fresh):
                with self.assertRaisesRegex(InventoryFailure, "^caption_revalidation_changed$"):
                    revalidate_primary_caption(inventory, selected, fresh, current_job_id="fixture-job")
        with self.assertRaisesRegex(InventoryFailure, "^caption_inventory_identity$"):
            revalidate_primary_caption(inventory, selected, dict(original, id="other"),
                                       current_job_id="fixture-job")
        with self.assertRaisesRegex(InventoryFailure, "^caption_inventory_context$"):
            revalidate_primary_caption(inventory, selected, original, current_job_id="other")
        with self.assertRaisesRegex(InventoryFailure, "^caption_inventory_cancelled$"):
            revalidate_primary_caption(inventory, selected, original, current_job_id="fixture-job",
                                       cancelled=lambda: True)

    def test_unqualified_locator_is_preliminary_only(self):
        for declaration in ({"ext": "vtt", "data": "WEBVTT"},
                            track(http_headers={"Referer": URL}),
                            track(protocol="m3u8_native"),
                            track(url="http://media.example.com/caption")):
            with self.subTest(declaration=declaration):
                info = dict(INFO, subtitles={"ar": [declaration]})
                inventory = collect_primary_captions(self.request, info, current_job_id="fixture-job")
                self.assertEqual(len(inventory.tracks), 1)
                self.assertIsNone(inventory.tracks[0].locator_fingerprint)
                with self.assertRaisesRegex(InventoryFailure, "^caption_revalidation_context$"):
                    revalidate_primary_caption(inventory, inventory.tracks[0], info,
                                               current_job_id="fixture-job")
