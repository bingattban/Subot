import unittest
from smart_audio import LEGACY_FORMAT, smart_audio_enabled, smart_audio_format


def audio(id, abr, size, **changes):
    result = {"format_id": id, "abr": abr, "filesize": size, "acodec": "opus",
              "vcodec": "none", "language": "en", "protocol": "https",
              "has_drm": False, "asr": 48000, "audio_channels": 2}
    result.update(changes)
    return result


class SmartAudioTests(unittest.TestCase):
    def test_opt_in_only(self):
        self.assertFalse(smart_audio_enabled({}))
        self.assertFalse(smart_audio_enabled({"SUBOT_SMART_AUDIO_ENABLED": "yes"}))
        self.assertTrue(smart_audio_enabled({"SUBOT_SMART_AUDIO_ENABLED": "1"}))

    def test_exact_size_savings_and_quality(self):
        a = audio("a", 120, 750)
        b = audio("b", 160, 1000)
        video = {"format_id": "combined", "acodec": "opus", "vcodec": "vp9"}
        info = {"formats": [a, b, video]}
        self.assertEqual(smart_audio_format(info), "a/" + LEGACY_FORMAT)
        self.assertEqual(info["formats"], [a, b, video])

    def test_small_savings_low_bitrate_and_codec_difference(self):
        for a in (audio("a", 120, 850), audio("a", 64, 500),
                  audio("a", 120, 750, acodec="aac"),
                  audio("a", 120, 750, asr=44100),
                  audio("a", 120, 750, audio_channels=1)):
            self.assertEqual(smart_audio_format({"formats": [a, audio("b", 160, 1000)]}), LEGACY_FORMAT)

    def test_ambiguous_track_or_unreliable_inventory(self):
        for changes in ({"language": None}, {"language": "fr"}, {"language": []},
                        {"format_note": "commentary"}, {"audio_track": "alternate"},
                        {"language_preference": 1}, {"has_drm": True}, {"has_drm": None},
                        {"protocol": "m3u8_native"}, {"fragments": []}, {"manifest_url": "x"},
                        {"filesize": None, "filesize_approx": 500}, {"filesize": True},
                        {"abr": float("nan")}, {"format_id": "a/b"}):
            a = dict(audio("a", 120, 750), **changes)
            with self.subTest(changes=changes):
                self.assertEqual(smart_audio_format({"formats": [a, audio("b", 160, 1000)]}), LEGACY_FORMAT)

    def test_duplicate_ids_and_missing_formats(self):
        self.assertEqual(smart_audio_format({"formats": [audio("a", 120, 700), audio("a", 160, 1000)]}), LEGACY_FORMAT)
        for value in (None, {}, {"formats": []}, {"formats": [audio("a", 120, 750)]}):
            self.assertEqual(smart_audio_format(value), LEGACY_FORMAT)

    def test_duplicate_selector_in_combined_or_video_format(self):
        tracks = [audio("a", 120, 750), audio("b", 160, 1000)]
        for combined in (
            {"format_id": "a", "acodec": "opus", "vcodec": "vp9"},
            {"format_id": "a", "acodec": "none", "vcodec": "vp9"},
            {"format_id": "b", "acodec": "opus", "vcodec": "vp9"},
        ):
            self.assertEqual(smart_audio_format({"formats": tracks + [combined]}), LEGACY_FORMAT)

    def test_alternate_audio_evidence_outside_independent_tracks(self):
        tracks = [audio("a", 120, 750), audio("b", 160, 1000)]
        for changes in ({"language": "fr"}, {"audio_track": "alternate"},
                        {"language_preference": -1}, {"format_note": "audio description"}):
            combined = {"format_id": "v", "vcodec": "vp9", "acodec": "opus",
                        "language": "en", **changes}
            self.assertEqual(smart_audio_format({"formats": tracks + [combined]}), LEGACY_FORMAT)
        # Video-only metadata cannot introduce a competing audio track.
        video = {"format_id": "v", "vcodec": "vp9", "acodec": "none", "language": "fr"}
        self.assertEqual(smart_audio_format({"formats": tracks + [video]}), "a/" + LEGACY_FORMAT)

    def test_invalid_root_inventory_and_numeric_values(self):
        tracks = [audio("a", 120, 750), audio("b", 160, 1000)]
        self.assertEqual(smart_audio_format({"formats": tracks, "has_drm": True}), LEGACY_FORMAT)
        self.assertEqual(smart_audio_format({"formats": tracks + [None]}), LEGACY_FORMAT)
        self.assertEqual(smart_audio_format({"formats": tracks + [{}]*511}), LEGACY_FORMAT)
        for lang in ("", " ", "und", "mul", "zxx"):
            self.assertEqual(smart_audio_format({"formats": [dict(f, language=lang) for f in tracks]}), LEGACY_FORMAT)
        for changes in ({"abr": 10**1000}, {"asr": 10**1000}, {"audio_channels": True}):
            self.assertEqual(smart_audio_format({"formats": [dict(tracks[0], **changes), tracks[1]]}), LEGACY_FORMAT)

    def test_known_low_bitrate_does_not_block_safe_savings(self):
        tracks = [audio("low", 48, 300), audio("a", 120, 750),
                  audio("b", 160, 1000)]
        self.assertEqual(smart_audio_format({"formats": tracks}), "a/" + LEGACY_FORMAT)
        self.assertEqual(smart_audio_format({"formats": tracks[:1] + tracks[2:]}), LEGACY_FORMAT)

    def test_low_bitrate_must_still_match_reference_and_track_constraints(self):
        tracks = [audio("a", 120, 750), audio("b", 160, 1000)]
        for changes in ({"language": "fr"}, {"language": None}, {"has_drm": True},
                        {"audio_track": "alternate"}, {"acodec": "aac"},
                        {"asr": 44100}, {"audio_channels": 1}, {"filesize": 1000},
                        {"filesize": None}, {"protocol": "m3u8_native"},
                        {"format_id": "a"}, {"abr": 0}, {"abr": float("nan")}):
            low = dict(audio("low", 48, 300), **changes)
            with self.subTest(changes=changes):
                self.assertEqual(smart_audio_format({"formats": [low] + tracks}), LEGACY_FORMAT)

    def test_manifest(self):
        from runtime_safety import FINGERPRINT_FILES
        from tools.publish_space import MANAGED, PRIVATE
        self.assertEqual(FINGERPRINT_FILES.count("smart_audio.py"), 1)
        self.assertEqual(MANAGED.count("smart_audio.py"), 1)
        self.assertFalse(set(PRIVATE) & set(MANAGED))


if __name__ == "__main__":
    unittest.main()
