"""Focused offline strict-batch execution; fake engines are not qualification."""
from dataclasses import replace
from unittest import TestCase
from unittest.mock import Mock

from providers import strict_language_evidence
from translation_capability import (ARABIC, ENGLISH, CapabilityResult, CapabilityStatus,
                                    Cue, StrictTranslationError, translate_strict_batch)

REV = "a" * 64
FRENCH = strict_language_evidence("fr")
CUES = (Cue(1, 100, 200, "Bonjour"), Cue(2, 300, 400, "Merci"))


def adapter(source, target, texts, engine="argos", revision=REV):
    result = Mock()
    ready = CapabilityResult(CapabilityStatus.READY, engine, revision)
    unavailable = CapabilityResult(CapabilityStatus.UNAVAILABLE)
    result.prepare.side_effect = lambda s, t: ready if (s, t) == (source, target) else unavailable

    def translate(s, t, cues):
        if (s, t) != (source, target):
            raise AssertionError("unexpected route")
        return CapabilityResult(CapabilityStatus.OK, engine, revision,
                                tuple(replace(cue, text=text) for cue, text in zip(cues, texts)))

    result.translate_bounded_batch.side_effect = translate
    return result


class StrictBatchTests(TestCase):
    def test_pivot_uses_real_intermediate_and_exact_provenance(self):
        first = adapter(FRENCH, ENGLISH, ("Hello", "Thanks"))
        second = adapter(ENGLISH, ARABIC, ("مرحبا", "شكرا"), engine="opus")
        validator = Mock(return_value=True)
        result = translate_strict_batch(FRENCH, CUES, (first, second), validate_leg=validator)
        first.translate_bounded_batch.assert_called_once_with(FRENCH, ENGLISH, CUES)
        intermediate = second.translate_bounded_batch.call_args.args[2]
        self.assertEqual(tuple(c.text for c in intermediate), ("Hello", "Thanks"))
        self.assertEqual(validator.call_count, 2)
        self.assertEqual(tuple(c.text for c in result.cues), ("مرحبا", "شكرا"))
        self.assertEqual([(x.source, x.target, x.engine_reference) for x in result.route],
                         [(FRENCH, ENGLISH, "argos:" + REV), (ENGLISH, ARABIC, "opus:" + REV)])
        self.assertEqual([(c.cue_id, c.start_ms, c.end_ms) for c in result.cues],
                         [(c.cue_id, c.start_ms, c.end_ms) for c in CUES])
        self.assertNotIn("مرحبا", repr(result))

    def test_arabic_passthrough_and_english_single_leg(self):
        engine = adapter(ENGLISH, ARABIC, ("مرحبا", "شكرا"), engine="opus")
        validator = Mock(return_value=True)
        original = tuple(replace(c, text="نص عربي") for c in CUES)
        result = translate_strict_batch(ARABIC, original, (engine,), validate_leg=validator)
        self.assertIs(result.cues, original)
        self.assertEqual(result.route, ())
        engine.prepare.assert_not_called()
        engine.translate_bounded_batch.assert_not_called()
        validator.assert_not_called()
        result = translate_strict_batch(ENGLISH, CUES, (engine,), validate_leg=validator)
        self.assertEqual(len(result.route), 1)
        engine.translate_bounded_batch.assert_called_once_with(ENGLISH, ARABIC, CUES)

    def test_failed_leg_retries_only_that_leg(self):
        first = adapter(FRENCH, ENGLISH, ("Hello", "Thanks"))
        invalid = adapter(ENGLISH, ARABIC, ("bad", "bad"), engine="opus")
        alternate = adapter(ENGLISH, ARABIC, ("مرحبا", "شكرا"), revision="b" * 64)
        validator = Mock(side_effect=[True, False, True])
        result = translate_strict_batch(FRENCH, CUES, (first, invalid, alternate),
                                        validate_leg=validator)
        self.assertEqual(first.translate_bounded_batch.call_count, 1)
        self.assertEqual(invalid.translate_bounded_batch.call_args,
                         alternate.translate_bounded_batch.call_args)
        self.assertEqual(result.route[-1].engine_reference, "argos:" + "b" * 64)
        self.assertEqual(tuple(c.text for c in result.cues), ("مرحبا", "شكرا"))

    def test_missing_route_bad_mapping_revision_and_cancellation(self):
        first = adapter(FRENCH, ENGLISH, ("Hello", "Thanks"))
        direct = adapter(FRENCH, ARABIC, ("مرحبا", "شكرا"))
        with self.assertRaisesRegex(StrictTranslationError, "^translation_route_unavailable$"):
            translate_strict_batch(FRENCH, CUES, (first, direct), validate_leg=lambda *x: True)
        first.translate_bounded_batch.assert_not_called()
        direct.translate_bounded_batch.assert_not_called()
        for modified, revision in ((replace(CUES[0], start_ms=99), REV), (CUES[0], "b" * 64)):
            engine = adapter(ENGLISH, ARABIC, ("مرحبا", "شكرا"), engine="opus")
            engine.translate_bounded_batch.side_effect = None
            engine.translate_bounded_batch.return_value = CapabilityResult(
                CapabilityStatus.OK, "opus", revision, (modified, CUES[1]))
            with self.assertRaisesRegex(StrictTranslationError, "^translation_leg_failed$"):
                translate_strict_batch(ENGLISH, CUES, (engine,), validate_leg=lambda *x: True)
        with self.assertRaisesRegex(StrictTranslationError, "^translation_cancelled$"):
            translate_strict_batch(FRENCH, CUES, (first,), validate_leg=lambda *x: True,
                                   cancelled=lambda: True)
