"""Offline diagnostic evidence for existing translation routes and metadata."""
from unittest import TestCase
from unittest.mock import patch
import test_explicit_argos_pivot as pivot
import test_phase70_video_metadata as metadata
from runtime_safety import RuntimeEvents
from video_duration import VideoDurationError
from video_selection import candidate_from_info


class TranslationEvidenceTests(TestCase):
    def setUp(self):
        self.h = pivot.ExplicitPivotTests()
        self.addCleanup(self.h.doCleanups)
        self.h.setUp()
        self.events = RuntimeEvents()
        p = patch("runtime_safety.runtime_events", self.events)
        p.start()
        self.addCleanup(p.stop)

    def test_route_unavailable_preserves_exception(self):
        with self.assertRaises(RuntimeError):
            self.h.s._translate_argos(pivot.FR, "fr")
        self.assertIn("translation_route_unavailable", self.events.report())
        self.assertNotIn("fr", self.h.s._ready_routes)

    def test_first_leg_exception_preserves_error_and_stops_second(self):
        first = self.h.pair("fr", "en", pivot.EN)
        first.translate.side_effect = RuntimeError("private-fixture")
        with self.assertRaisesRegex(RuntimeError, "private-fixture"):
            self.h.s._translate_argos(pivot.FR, "fr")
        self.h.s.opus.translate_batch.assert_not_called()
        report = self.events.report()
        self.assertIn("translation_first_leg_failed", report)
        self.assertNotIn("private-fixture", report)

    def test_invalid_first_leg_is_not_second_leg_failure(self):
        self.h.pair("fr", "en", pivot.FR)
        with self.assertRaises(RuntimeError):
            self.h.s._translate_argos(pivot.FR, "fr")
        self.h.s.opus.translate_batch.assert_not_called()
        self.assertIn("translation_first_leg_invalid", self.events.report())
        self.assertNotIn("translation_second_leg", self.events.report())

    def test_neural_rejection_preserves_fallback(self):
        self.h.pair("fr", "en", pivot.EN)
        second = self.h.pair("en", "ar", pivot.AR)
        self.h.s.opus.translate_batch.return_value = [pivot.EN]
        self.assertEqual(self.h.s._translate_argos(pivot.FR, "fr"), pivot.AR)
        second.translate.assert_called_once_with(pivot.EN)
        self.assertTrue(self.h.s._opus_fallback)
        self.assertIn("| fallback | translation_neural_leg_rejected", self.events.report())

    def test_neural_exception_is_second_leg_failure_without_new_retry(self):
        self.h.pair("fr", "en", pivot.EN)
        second = self.h.pair("en", "ar", pivot.AR)
        self.h.s.opus.translate_batch.side_effect = RuntimeError("private-fixture")
        with self.assertRaises(RuntimeError):
            self.h.s._translate_argos(pivot.FR, "fr")
        second.translate.assert_not_called()
        self.assertIn("translation_second_leg_failed", self.events.report())
        self.assertNotIn("private-fixture", self.events.report())

    def test_invalid_second_leg_rejected(self):
        self.h.pair("fr", "en", pivot.EN)
        self.h.s.opus.supports.return_value = False
        self.h.pair("en", "ar", pivot.EN)
        with self.assertRaises(RuntimeError):
            self.h.s._translate_argos(pivot.FR, "fr")
        self.assertIn("translation_second_leg_invalid", self.events.report())

    def test_invalid_direct_output_rejected(self):
        self.h.pair("fr", "ar", pivot.FR)
        with self.assertRaises(RuntimeError):
            self.h.s._translate_argos(pivot.FR, "fr")
        self.assertIn("translation_arabic_invalid", self.events.report())

    def test_unknown_language_does_not_install(self):
        with self.assertRaises(RuntimeError):
            self.h.s._ensure_translation_route_unlocked(None)
        self.h.install.assert_not_called()
        self.assertIn("translation_unknown_language", self.events.report())


class MetadataEvidenceTests(TestCase):
    def setUp(self):
        self.h = metadata.VideoMetadataTests()
        self.addCleanup(self.h.doCleanups)
        self.h.setUp()
        self.events = RuntimeEvents()
        self.env = self.h.service.get_video_info.__func__.__globals__
        self.env["runtime_events"] = self.events
        p = patch("runtime_safety.runtime_events", self.events)
        p.start()
        self.addCleanup(p.stop)

    def test_identity_rejection_preserves_duration_policy(self):
        self.h.reset()
        item = candidate_from_info(metadata.INFO, metadata.URL)
        self.h.reset(id="changed")
        with self.assertRaises(VideoDurationError) as caught:
            self.h.service.get_video_info(metadata.URL, expected_identity=item.identity)
        self.assertEqual(caught.exception.reason, "duration_policy")
        self.h.service._browser_candidates.assert_not_called()
        self.h.service._probe_finite_direct_media.assert_not_called()
        self.assertIn("| metadata | blocked | metadata_identity_mismatch", self.events.report())

    def test_explicit_empty_metadata_not_generic_transport_error(self):
        self.h.service._extract_video_metadata.side_effect = self.env["NoVideoMetadata"]()
        self.h.service._browser_candidates.return_value = []
        self.assertIsNone(self.h.service.get_video_info(metadata.URL))
        self.h.service._browser_candidates.assert_called_once()
        self.assertIn("| metadata | failed | metadata_no_media", self.events.report())
        self.assertNotIn(metadata.URL, self.events.report())

    def test_explicit_empty_metadata_offers_existing_alternative(self):
        self.h.service._extract_video_metadata.side_effect = self.env["NoVideoMetadata"]()
        options = (candidate_from_info(metadata.INFO, metadata.URL),)
        self.h.service._browser_candidates.return_value = options
        self.assertEqual(self.h.service.get_video_info(metadata.URL),
                         {"_subot_browser_options": options})
        self.h.service._browser_candidates.assert_called_once_with(metadata.URL)
        self.h.service._probe_finite_direct_media.assert_not_called()
        report = self.events.report()
        self.assertIn("| metadata | fallback | metadata_alternative_offered | count=1", report)
        self.assertNotIn("| metadata | ok", report)
        self.assertNotIn(metadata.URL, report)

    def test_selected_empty_metadata_never_offers_alternative(self):
        self.h.service._extract_video_metadata.side_effect = self.env["NoVideoMetadata"]()
        item = candidate_from_info(metadata.INFO, metadata.URL)
        self.assertIsNone(self.h.service.get_video_info(metadata.URL, expected_identity=item.identity))
        self.h.service._browser_candidates.assert_not_called()
        self.h.service._probe_finite_direct_media.assert_not_called()
        report = self.events.report()
        self.assertIn("| metadata | failed | metadata_no_media", report)
        self.assertNotIn("metadata_alternative_offered", report)
