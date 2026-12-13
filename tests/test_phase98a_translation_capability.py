"""Offline orchestration checks; mock engines do not establish model quality."""
from unittest import TestCase
from unittest.mock import Mock
from dataclasses import FrozenInstanceError
from providers import strict_language_evidence
from translation_capability import (CapabilityStatus as S, CapabilityResult, Cue,
                                    OpusCapability, strict_caption_legs, valid_batch,
                                    MAX_BATCH_CUES, MAX_BATCH_CHARS, ENGLISH, ARABIC)
from runtime_safety import FINGERPRINT_FILES
from tools.publish_space import MANAGED


class CapabilityTests(TestCase):
    def setUp(self):
        self.engine = Mock()
        self.engine.supports.return_value = True
        self.engine.revision = "a" * 64
        self.engine.translate_batch.return_value = ["نص تجريبي", "مثال"]
        self.validate = Mock(return_value=True)
        self.adapter = OpusCapability(self.engine, approved_revision=self.engine.revision,
                                      validate=self.validate)
        self.cues = (Cue(7, 100, 500, "fixture one"), Cue(9, 600, 900, "fixture two"))

    def test_exact_route_plan_all_ranks(self):
        for code in ("ar", "en", "fr", "de", "es", "ru", "zh-Hans", "zh-Hant",
                     "ko", "ja", "fil", "tl", "pt"):
            with self.subTest(code=code):
                source = strict_language_evidence(code)
                legs = strict_caption_legs(source)
                if code == "ar":
                    self.assertEqual(legs, ())
                elif code == "en":
                    self.assertEqual([(x.source.code, x.target.code) for x in legs], [("en", "ar")])
                else:
                    self.assertEqual([(x.source, x.target) for x in legs],
                                     [(source, ENGLISH), (ENGLISH, ARABIC)])
        self.engine.translate_batch.assert_not_called()

    def test_unknown_source_rejected(self):
        with self.assertRaises(ValueError):
            strict_caption_legs(None)

    def test_opus_refuses_wrong_endpoint_without_inference(self):
        for source, target in ((strict_language_evidence("fr"), ARABIC),
                               (strict_language_evidence("fr"), ENGLISH),
                               (ENGLISH, ENGLISH), (ENGLISH, strict_language_evidence("ar-Latn"))):
            self.assertIs(self.adapter.translate_bounded_batch(source, target, self.cues).status,
                          S.UNAVAILABLE)
        self.engine.supports.assert_not_called()
        self.engine.translate_batch.assert_not_called()

    def test_unqualified_or_missing_model_fails_closed(self):
        for adapter in (OpusCapability(self.engine),
                        OpusCapability(self.engine, approved_revision="b" * 64, validate=self.validate),
                        OpusCapability(self.engine, approved_revision=self.engine.revision)):
            self.assertIs(adapter.translate_bounded_batch(ENGLISH, ARABIC, self.cues).status,
                          S.UNQUALIFIED)
        self.engine.supports.return_value = False
        self.assertIs(self.adapter.prepare(ENGLISH, ARABIC).status, S.UNAVAILABLE)
        self.engine.translate_batch.assert_not_called()

    def test_success_preserves_cue_mapping_and_provenance(self):
        result = self.adapter.translate_bounded_batch(ENGLISH, ARABIC, self.cues)
        self.assertIs(result.status, S.OK)
        self.assertEqual(result.revision, "a" * 64)
        self.assertEqual(result.engine, "opus")
        self.assertEqual([(x.cue_id, x.start_ms, x.end_ms) for x in result.cues],
                         [(x.cue_id, x.start_ms, x.end_ms) for x in self.cues])
        self.engine.translate_batch.assert_called_once_with([c.text for c in self.cues])
        self.assertEqual(self.validate.call_count, 2)
        self.assertNotIn("fixture one", repr(self.cues))
        self.assertNotIn("نص تجريبي", repr(result))
        with self.assertRaises(FrozenInstanceError):
            result.cues[0].start_ms = 0

    def test_batch_bounds_and_duplicate_ids(self):
        for cues in ((), list(self.cues), (self.cues[0], self.cues[0]),
                     tuple(Cue(i, 0, 1, "x") for i in range(MAX_BATCH_CUES + 1)),
                     (Cue(0, 0, 1, "x" * MAX_BATCH_CHARS), Cue(1, 0, 1, "x"))):
            self.assertFalse(valid_batch(cues))
            self.assertIs(self.adapter.translate_bounded_batch(ENGLISH, ARABIC, cues).status,
                          S.INVALID_INPUT)
        self.engine.translate_batch.assert_not_called()

    def test_invalid_engine_result_never_returns_partial_cues(self):
        for values in (None, ["نص"], ["نص", None], ["نص", ""],
                       ["x" * MAX_BATCH_CHARS, "x"]):
            self.engine.translate_batch.return_value = values
            result = self.adapter.translate_bounded_batch(ENGLISH, ARABIC, self.cues)
            self.assertIs(result.status, S.INVALID_OUTPUT)
            self.assertEqual(result.cues, ())

    def test_target_validator_rejection_and_exception(self):
        self.validate.side_effect = [True, False]
        result = self.adapter.translate_bounded_batch(ENGLISH, ARABIC, self.cues)
        self.assertIs(result.status, S.INVALID_OUTPUT)
        self.assertEqual(result.cues, ())
        self.validate.side_effect = RuntimeError("private fixture")
        result = self.adapter.translate_bounded_batch(ENGLISH, ARABIC, self.cues)
        self.assertIs(result.status, S.ENGINE_FAILED)
        self.assertNotIn("private fixture", repr(result))

    def test_revision_change_or_engine_failure_not_success(self):
        def change(_):
            self.engine.revision = "b" * 64
            return ["نص", "مثال"]
        self.engine.translate_batch.side_effect = change
        self.assertIs(self.adapter.translate_bounded_batch(ENGLISH, ARABIC, self.cues).status,
                      S.INVALID_OUTPUT)
        self.engine.revision = "a" * 64
        self.engine.translate_batch.side_effect = RuntimeError("private fixture")
        result = self.adapter.translate_bounded_batch(ENGLISH, ARABIC, self.cues)
        self.assertIs(result.status, S.ENGINE_FAILED)
        self.assertNotIn("private fixture", repr(result))

    def test_result_contract_and_manifest(self):
        with self.assertRaises(ValueError):
            CapabilityResult(S.OK)
        with self.assertRaises(ValueError):
            CapabilityResult(S.UNAVAILABLE, cues=self.cues)
        self.assertIn("translation_capability.py", MANAGED)
        self.assertIn("translation_capability.py", FINGERPRINT_FILES)
