"""Stable, safe duration diagnostics without changing the existing policy."""
import subprocess
from unittest import TestCase
from unittest.mock import patch
from video_duration import (VideoDurationError, require_duration, require_video_info,
                            check_audio_duration, MAX_VIDEO_SECONDS, FFPROBE_TIMEOUT)
from runtime_safety import RuntimeEvents

class DurationReasonTests(TestCase):
    def reason(self, func, value, expected):
        with self.assertRaises(VideoDurationError) as caught:
            func(value)
        self.assertEqual(caught.exception.reason, expected)
        return caught.exception

    def test_invalid_values_and_limit(self):
        for value in (None, False, True, 0, -1, float("nan"), float("inf"), "private"):
            self.reason(require_duration, value, "duration_unknown")
        self.assertEqual(require_duration(MAX_VIDEO_SECONDS), MAX_VIDEO_SECONDS)
        self.reason(require_duration, MAX_VIDEO_SECONDS + 1, "duration_over_limit")

    def test_playlist_and_live_are_distinct(self):
        for value in (None, {"_type":"playlist","duration":60}, {"entries":[],"duration":60}):
            self.reason(require_video_info, value, "duration_playlist")
        for value in ({"is_live":True,"duration":60},{"live_status":"post_live","duration":60}):
            self.reason(require_video_info, value, "duration_live")
        self.assertEqual(require_video_info({"duration":60,"live_status":"was_live"}), 60)

    @patch("video_duration.subprocess.check_output")
    def test_probe_timeout_failure_and_unknown_are_distinct(self, probe):
        probe.side_effect=subprocess.TimeoutExpired("ffprobe",FFPROBE_TIMEOUT)
        self.reason(check_audio_duration, "private.wav", "duration_probe_timeout")
        probe.side_effect=OSError("private-path")
        self.reason(check_audio_duration, "private.wav", "duration_probe_failed")
        probe.side_effect=None
        probe.return_value="N/A"
        self.reason(check_audio_duration, "private.wav", "duration_unknown")
        probe.return_value="60"
        self.assertEqual(check_audio_duration("private.wav"), 60)

    def test_fixed_reason_and_report_do_not_expose_raw_input(self):
        unknown=VideoDurationError("private-message", reason="private-key")
        self.assertEqual(unknown.reason,"duration_policy")
        self.assertEqual(str(unknown),"private-message")
        events=RuntimeEvents()
        for reason in ("duration_unknown","duration_over_limit","duration_playlist","duration_live",
                       "duration_probe_timeout","duration_probe_failed","duration_size_exceeded",
                       "duration_incomplete_file"):
            events.record("video","duration","blocked",detail=reason)
            self.assertIn(reason,events.report())
        events.record("video","duration","blocked",detail=unknown.reason)
        self.assertNotIn("private",events.report())
