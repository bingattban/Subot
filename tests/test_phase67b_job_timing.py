"""Privacy and regression coverage for real-job timing report fields."""
import unittest
from runtime_safety import RuntimeEvents


class JobTimingTests(unittest.TestCase):
    def test_completed_routes_and_cache_markers(self):
        events = RuntimeEvents()
        for route in ("ready_arabic", "foreign_caption", "audio_pipeline", "resumed_delivery"):
            events.record("video", "job_timing", "ok", detail=route, elapsed=2.5)
        for cache in ("audio_output_cache", "audio_transcript_cache", "audio_cpu_cache"):
            events.record("video", "job_timing", "ok", detail=cache)
        report = events.report()
        for route in ("ready_arabic", "foreign_caption", "audio_pipeline", "resumed_delivery"):
            self.assertIn(f"video | job_timing | ok | {route} | elapsed=2.50s", report)
        for cache in ("audio_output_cache", "audio_transcript_cache", "audio_cpu_cache"):
            self.assertIn(f"video | job_timing | ok | {cache}\n", report)

    def test_large_audio_size_and_duration_are_separate(self):
        events = RuntimeEvents()
        events.record("video", "download", "ok", detail="audio_transfer",
                      byte_count=75_000_000, elapsed=4.5)
        events.record("video", "transcribe", "ok", detail="audio_decode_pipeline",
                      audio_seconds=1800.25, elapsed=90.5)
        report = events.report()
        self.assertIn("audio_transfer | bytes=75000000 | elapsed=4.50s", report)
        self.assertIn("audio_decode_pipeline | audio_seconds=1800.250 | elapsed=90.50s", report)

    def test_invalid_metrics_and_private_text_are_never_retained(self):
        events = RuntimeEvents()
        for invalid in (True, -1, 2**41, float("inf"), "secret-fixture", None):
            events.record("video", "job_timing", "ok", detail="private-title-fixture",
                          byte_count=invalid, audio_seconds=invalid)
        report = events.report()
        self.assertNotIn("bytes=", report)
        self.assertNotIn("audio_seconds=", report)
        self.assertNotIn("secret-fixture", report)
        self.assertNotIn("private-title-fixture", report)


if __name__ == "__main__":
    unittest.main()
