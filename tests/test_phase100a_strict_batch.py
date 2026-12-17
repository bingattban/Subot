"""Focused offline strict-batch execution; fake engines are not qualification."""
from dataclasses import replace
from unittest import TestCase
from unittest.mock import Mock

from providers import strict_language_evidence
from translation_capability import (ARABIC, ENGLISH, CapabilityResult, CapabilityStatus,
                                    Cue, StrictTranslationError, translate_strict_batch,
                                    translate_strict_document, MAX_BATCH_CUES,
                                    MAX_DOCUMENT_BYTES)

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


class StrictDocumentTests(TestCase):
    @staticmethod
    def document():
        return tuple(Cue(i, i * 1000, i * 1000 + 500, "Bonjour")
                     for i in range(MAX_BATCH_CUES + 1))

    @staticmethod
    def engine(source, target, text, engine="argos", revision=REV):
        item = adapter(source, target, (), engine=engine, revision=revision)
        item.translate_bounded_batch.side_effect = lambda s, t, cues: CapabilityResult(
            CapabilityStatus.OK, engine, revision,
            tuple(replace(cue, text=text) for cue in cues))
        return item

    def test_complete_pivot_validates_entire_intermediate_before_second_leg(self):
        original = self.document()
        first = self.engine(FRENCH, ENGLISH, "Hello")
        second = self.engine(ENGLISH, ARABIC, "مرحبا", engine="opus")
        events = []

        def validate_document(leg, before, after):
            events.append((leg.target, len(after)))
            if leg.target == ENGLISH:
                second.translate_bounded_batch.assert_not_called()
                self.assertTrue(all(c.text == "Hello" for c in after))
            return True

        result = translate_strict_document(FRENCH, original, (first, second),
                                           validate_leg=lambda *args: True,
                                           validate_document=validate_document)
        self.assertEqual(events, [(ENGLISH, len(original)), (ARABIC, len(original))])
        self.assertEqual(first.translate_bounded_batch.call_count, 2)
        self.assertEqual(second.translate_bounded_batch.call_count, 2)
        self.assertEqual([c.cue_id for c in result.cues], [c.cue_id for c in original])
        self.assertEqual([c.start_ms for c in result.cues], [c.start_ms for c in original])
        self.assertTrue(all(c.text == "مرحبا" for c in result.cues))
        self.assertEqual(len(result.route), 2)

    def test_failed_later_batch_restarts_only_failed_leg_without_mixing(self):
        original = self.document()
        first = self.engine(FRENCH, ENGLISH, "Hello")
        primary = self.engine(ENGLISH, ARABIC, "مرحبا", engine="opus")
        primary.translate_bounded_batch.side_effect = [
            CapabilityResult(CapabilityStatus.OK, "opus", REV,
                             tuple(replace(c, text="مرحبا") for c in original[:-1])),
            CapabilityResult(CapabilityStatus.ENGINE_FAILED)]
        alternate = self.engine(ENGLISH, ARABIC, "أهلا", revision="b" * 64)
        result = translate_strict_document(FRENCH, original, (first, primary, alternate),
                                           validate_leg=lambda *args: True,
                                           validate_document=lambda *args: True)
        self.assertEqual(first.translate_bounded_batch.call_count, 2)
        self.assertEqual(alternate.translate_bounded_batch.call_count, 2)
        self.assertTrue(all(c.text == "أهلا" for c in result.cues))
        self.assertEqual(result.route[-1].engine_reference, "argos:" + "b" * 64)
        self.assertEqual(alternate.translate_bounded_batch.call_args_list[0].args[2][0].text,
                         "Hello")

    def test_document_rejection_bounds_cancellation_and_original_arabic(self):
        original = self.document()
        first = self.engine(FRENCH, ENGLISH, "Hello")
        second = self.engine(ENGLISH, ARABIC, "مرحبا", engine="opus")
        with self.assertRaisesRegex(StrictTranslationError, "^translation_leg_failed$"):
            translate_strict_document(FRENCH, original, (first, second),
                                       validate_leg=lambda *args: True,
                                       validate_document=lambda *args: False)
        second.translate_bounded_batch.assert_not_called()
        validator = Mock(return_value=True)
        arabic = tuple(replace(c, text="نص عربي") for c in original)
        result = translate_strict_document(ARABIC, arabic, (), validate_leg=validator,
                                           validate_document=validator)
        self.assertIs(result.cues, arabic)
        validator.assert_not_called()
        oversize = tuple(Cue(i, i * 1000, i * 1000 + 500, "a" * 16000)
                         for i in range(MAX_DOCUMENT_BYTES // 16000 + 1))
        for invalid in (original + (original[0],), oversize,
                        (replace(original[0], text="\ud800"),)):
            with self.assertRaisesRegex(StrictTranslationError, "^translation_invalid_input$"):
                translate_strict_document(ARABIC, invalid, (), validate_leg=validator,
                                           validate_document=validator)
        with self.assertRaisesRegex(StrictTranslationError, "^translation_cancelled$"):
            translate_strict_document(FRENCH, original, (first, second),
                                       validate_leg=validator, validate_document=validator,
                                       cancelled=lambda: True)


class StrictLegCacheTests(TestCase):
    def test_exact_leg_cache_identity_and_revision_isolation(self):
        from translation_capability import LegRequest, strict_leg_cache_key
        ready = CapabilityResult(CapabilityStatus.READY, "argos", REV)
        leg = LegRequest(FRENCH, ENGLISH)
        def key(route=leg, cues=CUES, model=ready, namespace="c"*64, glossary="d"*64):
            return strict_leg_cache_key(route, cues, model,
                                        namespace_revision=namespace, glossary_revision=glossary)
        baseline = key()
        self.assertEqual(key(), baseline)
        self.assertRegex(baseline, r"^[0-9a-f]{64}$")
        for changed in (key(route=LegRequest(ENGLISH, ARABIC)),
                        key(cues=(replace(CUES[0], text="Salut"), CUES[1])),
                        key(cues=(replace(CUES[0], start_ms=99), CUES[1])),
                        key(model=replace(ready, revision="b"*64)),
                        key(namespace="e"*64), key(glossary="f"*64)):
            self.assertNotEqual(baseline, changed)
        with self.assertRaisesRegex(StrictTranslationError, "^translation_cache_context$"):
            key(route=LegRequest(FRENCH, ARABIC))
        with self.assertRaisesRegex(StrictTranslationError, "^translation_cache_context$"):
            key(namespace="unverified")

    def test_validated_pivot_cache_reads_exact_intermediate_and_skips_inference(self):
        from translation_capability import (LegRequest, StrictLegCacheEntry,
                                            StrictLegCacheReader, strict_leg_cache_key)
        intermediate = tuple(replace(c, text=t) for c, t in zip(CUES, ("Hello", "Thanks")))
        arabic = tuple(replace(c, text=t) for c, t in zip(CUES, ("مرحبا", "شكرا")))
        context = {"namespace_revision": "c"*64, "glossary_revision": "d"*64}
        first_key = strict_leg_cache_key(LegRequest(FRENCH, ENGLISH), CUES,
                                         CapabilityResult(CapabilityStatus.READY, "argos", REV),
                                         **context)
        second_key = strict_leg_cache_key(LegRequest(ENGLISH, ARABIC), intermediate,
                                          CapabilityResult(CapabilityStatus.READY, "opus", REV),
                                          **context)
        entries = {
            first_key: StrictLegCacheEntry(first_key, CapabilityResult(
                CapabilityStatus.OK, "argos", REV, intermediate)),
            second_key: StrictLegCacheEntry(second_key, CapabilityResult(
                CapabilityStatus.OK, "opus", REV, arabic)),
        }
        lookup = Mock(side_effect=entries.get)
        first = adapter(FRENCH, ENGLISH, ("Hello", "Thanks"))
        second = adapter(ENGLISH, ARABIC, ("مرحبا", "شكرا"), engine="opus")
        validated = []

        def validate(leg, before, after):
            validated.append((leg, before, after))
            return True

        reader = StrictLegCacheReader(lookup, **context)
        result = translate_strict_document(FRENCH, CUES, (first, second),
                                           validate_leg=lambda *x: True,
                                           validate_document=validate,
                                           cache_reader=reader)
        self.assertEqual([c.args[0] for c in lookup.call_args_list], [first_key, second_key])
        self.assertEqual(validated, [(LegRequest(FRENCH, ENGLISH), CUES, intermediate),
                                     (LegRequest(ENGLISH, ARABIC), intermediate, arabic)])
        self.assertEqual(result.cues, arabic)
        self.assertEqual([r.engine_reference for r in result.route], ["argos:" + REV, "opus:" + REV])
        first.translate_bounded_batch.assert_not_called()
        second.translate_bounded_batch.assert_not_called()
        lookup.reset_mock()
        self.assertIs(translate_strict_document(ARABIC, arabic, (), validate_leg=validate,
                                                 validate_document=validate,
                                                 cache_reader=reader).cues, arabic)
        lookup.assert_not_called()

    def test_rejected_cache_entry_falls_back_to_qualified_engine(self):
        from translation_capability import StrictLegCacheEntry, StrictLegCacheReader
        original = tuple(replace(c, text="Hello") for c in CUES)
        correct = tuple(replace(c, text="مرحبا") for c in original)
        wrong_mapping = (replace(correct[0], start_ms=99), correct[1])
        invalid_semantics = tuple(replace(c, text="invalid") for c in correct)
        for output, revision, key_matches in ((wrong_mapping, REV, True),
                                                (correct, "b"*64, True),
                                                (correct, REV, False),
                                                (invalid_semantics, REV, True)):
            engine = adapter(ENGLISH, ARABIC, ("مرحبا", "مرحبا"), engine="opus")
            reader = StrictLegCacheReader(
                lambda key: StrictLegCacheEntry(key if key_matches else "0"*64,
                                                CapabilityResult(CapabilityStatus.OK, "opus",
                                                                 revision, output)),
                "c"*64, "d"*64)
            result = translate_strict_document(
                ENGLISH, original, (engine,), validate_leg=lambda *args: True,
                validate_document=lambda leg, before, after: after == correct,
                cache_reader=reader)
            self.assertEqual(result.cues, correct)
            engine.translate_bounded_batch.assert_called_once_with(ENGLISH, ARABIC, original)

    def test_existing_glossary_snapshot_applies_only_to_arabic_leg(self):
        import json
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from translation_memory import TranslationMemory

        with TemporaryDirectory() as root:
            path = Path(root) / "glossary.json"
            path.write_text(json.dumps({"exact_phrases": {
                "hello": "أهلا", "bonjour": "غير مسموح"}}), encoding="utf-8")
            memory = TranslationMemory(str(path))
            try:
                glossary = memory.snapshot_arabic_glossary()
                self.assertEqual(glossary.lookup("HELLO!"),
                                 memory.lookup_glossary("HELLO!", "en"))
                path.write_text(json.dumps({"exact_phrases": {"hello": "مرحبا"}}),
                                encoding="utf-8")
                memory.reload_glossary()
                self.assertNotEqual(glossary.revision, memory.snapshot_arabic_glossary().revision)
                self.assertEqual(glossary.lookup("Hello"), "أهلا")
                self.assertIsNone(glossary.lookup("Hello world"))
            finally:
                memory.close()

        first = adapter(FRENCH, ENGLISH, ("Hello", "Thanks"))
        second = adapter(ENGLISH, ARABIC, ("مرحبا", "شكرا"), engine="opus")
        result = translate_strict_document(
            FRENCH, CUES, (first, second), validate_leg=lambda *args: True,
            validate_document=lambda *args: True, arabic_glossary=glossary)
        self.assertEqual(tuple(c.text for c in second.translate_bounded_batch.call_args.args[2]),
                         ("Hello", "Thanks"))
        self.assertEqual(tuple(c.text for c in result.cues), ("أهلا", "شكرا"))
        self.assertEqual([(c.cue_id, c.start_ms, c.end_ms) for c in result.cues],
                         [(c.cue_id, c.start_ms, c.end_ms) for c in CUES])
        self.assertIs(translate_strict_document(
            ARABIC, result.cues, (), validate_leg=lambda *args: True,
            validate_document=lambda *args: True, arabic_glossary=glossary).cues, result.cues)

    def test_glossary_revision_and_cached_content_must_agree(self):
        from strict_glossary import ArabicGlossarySnapshot
        from translation_capability import StrictLegCacheEntry, StrictLegCacheReader
        glossary = ArabicGlossarySnapshot({"hello": "أهلا"})
        original = tuple(replace(c, text="Hello") for c in CUES)
        wrong = tuple(replace(c, text="مرحبا") for c in original)
        for revision in ("0"*64, glossary.revision):
            engine = adapter(ENGLISH, ARABIC, ("مرحبا", "مرحبا"), engine="opus")
            lookup = Mock(side_effect=lambda key: StrictLegCacheEntry(
                key, CapabilityResult(CapabilityStatus.OK, "opus", REV, wrong)))
            reader = StrictLegCacheReader(lookup, "c"*64, revision)
            result = translate_strict_document(
                ENGLISH, original, (engine,), validate_leg=lambda *args: True,
                validate_document=lambda *args: True, cache_reader=reader,
                arabic_glossary=glossary)
            self.assertEqual(tuple(c.text for c in result.cues), ("أهلا", "أهلا"))
            engine.translate_bounded_batch.assert_called_once()
            self.assertEqual(lookup.call_count, int(revision == glossary.revision))

    def test_personal_glossary_only_applies_to_english_arabic_leg(self):
        import json
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from personal_glossary import PersonalGlossary
        from strict_glossary import ArabicGlossarySnapshot

        with TemporaryDirectory() as root:
            path = Path(root) / "personal.json"
            path.write_text(json.dumps({"languages": {
                "fr": {"Bonjour": "ترجمة فرنسية مباشرة"},
                "en": {"Hello": "أهلا بك"}}}), encoding="utf-8")
            personal = PersonalGlossary(path)
            general = ArabicGlossarySnapshot({"hello": "مرحبا", "thanks": "شكرا"})
            glossary = personal.snapshot_strict_arabic(general)
            self.assertEqual(glossary.lookup("Hello"), personal.lookup("Hello", "en"))
            self.assertEqual(glossary.lookup("HELLO"), "مرحبا")
            self.assertIsNone(glossary.lookup("Bonjour"))
            self.assertIsNone(glossary.lookup("Hello world"))
            self.assertEqual(personal.lookup("Bonjour", "fr"), "ترجمة فرنسية مباشرة")
            first = adapter(FRENCH, ENGLISH, ("Hello", "Thanks"))
            second = adapter(ENGLISH, ARABIC, ("مرحبا", "شكرا جزيلا"), engine="opus")
            result = translate_strict_document(
                FRENCH, CUES, (first, second), validate_leg=lambda *args: True,
                validate_document=lambda *args: True, arabic_glossary=glossary)
            self.assertEqual(tuple(c.text for c in second.translate_bounded_batch.call_args.args[2]),
                             ("Hello", "Thanks"))
            self.assertEqual(tuple(c.text for c in result.cues), ("أهلا بك", "شكرا"))
            self.assertEqual([(c.cue_id, c.start_ms, c.end_ms) for c in result.cues],
                             [(c.cue_id, c.start_ms, c.end_ms) for c in CUES])
            self.assertIs(translate_strict_document(
                ARABIC, result.cues, (), validate_leg=lambda *args: True,
                validate_document=lambda *args: True, arabic_glossary=glossary).cues, result.cues)

    def test_personal_snapshot_revision_isolation_prevents_stale_cache_use(self):
        import json
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from personal_glossary import PersonalGlossary
        from strict_glossary import ArabicGlossarySnapshot
        from translation_capability import StrictLegCacheReader

        with TemporaryDirectory() as root:
            path = Path(root) / "personal.json"
            general = ArabicGlossarySnapshot({"hello": "مرحبا"})
            path.write_text(json.dumps({"languages": {"en": {"Hello": "أهلا"}}}),
                            encoding="utf-8")
            before = PersonalGlossary(path).snapshot_strict_arabic(general)
            path.write_text(json.dumps({"languages": {"en": {"Hello": "أهلا بك"}}}),
                            encoding="utf-8")
            after = PersonalGlossary(path).snapshot_strict_arabic(general)
            self.assertNotEqual(before.revision, after.revision)
            self.assertNotEqual(general.revision, after.revision)
            self.assertEqual(before.lookup("Hello"), "أهلا")
            self.assertEqual(after.lookup("Hello"), "أهلا بك")
            original = tuple(replace(c, text="Hello") for c in CUES)
            engine = adapter(ENGLISH, ARABIC, ("مرحبا", "مرحبا"), engine="opus")
            lookup = Mock()
            result = translate_strict_document(
                ENGLISH, original, (engine,), validate_leg=lambda *args: True,
                validate_document=lambda *args: True,
                cache_reader=StrictLegCacheReader(lookup, "c"*64, before.revision),
                arabic_glossary=after)
            lookup.assert_not_called()
            engine.translate_bounded_batch.assert_called_once()
            self.assertEqual(tuple(c.text for c in result.cues), ("أهلا بك", "أهلا بك"))

    def _corpus_fixture(self, rows):
        import sqlite3
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from opensubtitles_memory import SubtitleCorpus, SCHEMA, CANONICAL_POLICY

        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        path = Path(root.name) / "corpus.sqlite3"
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT)")
            db.executemany("INSERT INTO metadata VALUES (?, ?)",
                           (("schema", SCHEMA), ("revision", "fixture"),
                            ("policy", CANONICAL_POLICY)))
            db.execute("CREATE TABLE phrases (source_lang TEXT, source TEXT, target TEXT)")
            db.executemany("INSERT INTO phrases VALUES (?, ?, ?)", rows)
        corpus = SubtitleCorpus(path)
        self.addCleanup(corpus.close)
        return corpus

    def test_existing_corpus_used_only_after_english_pivot_below_glossary(self):
        from strict_glossary import ArabicGlossarySnapshot
        corpus = self._corpus_fixture((
            ("fr", "Bonjour", "ترجمة مباشرة غير مسموحة"),
            ("en", "Hello", "ترجمة من الفهرس"),
            ("en", "Thanks", "شكرا لك"),
        ))
        glossary = ArabicGlossarySnapshot({"hello": "مرحبا"},
                                          personal_english={"Hello": "أهلا بك"})
        first = adapter(FRENCH, ENGLISH, ("Hello", "Thanks"))
        second = adapter(ENGLISH, ARABIC, ("أهلا", "شكرا"), engine="opus")
        result = translate_strict_document(
            FRENCH, CUES, (first, second), validate_leg=lambda *args: True,
            validate_document=lambda *args: True,
            arabic_glossary=glossary, arabic_corpus=corpus)
        self.assertEqual(tuple(c.text for c in second.translate_bounded_batch.call_args.args[2]),
                         ("Hello", "Thanks"))
        self.assertEqual(tuple(c.text for c in result.cues), ("أهلا بك", "شكرا لك"))
        self.assertEqual(corpus.hits, 1)
        self.assertEqual([(c.cue_id, c.start_ms, c.end_ms) for c in result.cues],
                         [(c.cue_id, c.start_ms, c.end_ms) for c in CUES])
        self.assertIs(translate_strict_document(
            ARABIC, result.cues, (), validate_leg=lambda *args: True,
            validate_document=lambda *args: True, arabic_corpus=corpus).cues, result.cues)
        self.assertEqual(corpus.hits, 1)

    def test_corpus_effective_content_revision_guards_cache(self):
        from strict_glossary import ArabicGlossarySnapshot
        from translation_capability import StrictLegCacheEntry, StrictLegCacheReader
        corpus = self._corpus_fixture((("en", "Hello", "أهلا بك"),))
        original = tuple(replace(c, text="Hello") for c in CUES)
        base = ArabicGlossarySnapshot({})
        current = base.with_corpus_english({"Hello": "أهلا بك"})
        expected = tuple(replace(c, text="أهلا بك") for c in original)
        self.assertNotEqual(base.revision, current.revision)
        for revision in (base.revision, current.revision):
            engine = adapter(ENGLISH, ARABIC, ("مرحبا", "مرحبا"), engine="opus")
            lookup = Mock(side_effect=lambda key: StrictLegCacheEntry(
                key, CapabilityResult(CapabilityStatus.OK, "opus", REV, expected)))
            result = translate_strict_document(
                ENGLISH, original, (engine,), validate_leg=lambda *args: True,
                validate_document=lambda *args: True,
                cache_reader=StrictLegCacheReader(lookup, "c"*64, revision),
                arabic_glossary=base, arabic_corpus=corpus)
            self.assertEqual(result.cues, expected)
            self.assertEqual(lookup.call_count, int(revision == current.revision))
            self.assertEqual(engine.translate_bounded_batch.call_count,
                             int(revision != current.revision))

    def test_protected_formatting_stays_outside_both_translation_legs(self):
        from strict_glossary import ArabicGlossarySnapshot
        original = (Cue(7, 100, 900, "Jean: <i>Bonjour</i> {name}\n- Merci %s"),)
        first = adapter(FRENCH, ENGLISH, ("Hello", "Thanks"))
        second = adapter(ENGLISH, ARABIC, ("مرحبا", "شكرا"), engine="opus")
        glossary = ArabicGlossarySnapshot({"hello": "أهلا"})
        intermediate = []

        def validate_document(leg, before, after):
            if leg.target == ENGLISH:
                intermediate.extend(after)
            return True

        result = translate_strict_document(
            FRENCH, original, (first, second), validate_leg=lambda *args: True,
            validate_document=validate_document, arabic_glossary=glossary)
        self.assertEqual(tuple(c.text for c in first.translate_bounded_batch.call_args.args[2]),
                         ("Bonjour", "Merci"))
        self.assertEqual(tuple(c.text for c in second.translate_bounded_batch.call_args.args[2]),
                         ("Hello", "Thanks"))
        self.assertEqual(intermediate[0].text, "Jean: <i>Hello</i> {name}\n- Thanks %s")
        self.assertEqual(result.cues, (replace(original[0],
                         text="Jean: <i>أهلا</i> {name}\n- شكرا %s"),))
        self.assertEqual(len(result.route), 2)

    def test_corrupt_structure_cache_and_engine_are_rejected(self):
        from translation_capability import StrictLegCacheReader, StrictLegCacheEntry
        original = (Cue(9, 100, 500, "<i>Hello</i>\n- Thanks"),)
        wrong = (replace(original[0], text="مرحبا\n- شكرا"),)
        lookup = Mock(side_effect=lambda key: StrictLegCacheEntry(
            key, CapabilityResult(CapabilityStatus.OK, "opus", REV, wrong)))
        primary = adapter(ENGLISH, ARABIC, ("<b>مرحبا</b>", "شكرا"), engine="opus")
        alternate = adapter(ENGLISH, ARABIC, ("أهلا", "شكرا"), revision="b"*64)
        result = translate_strict_document(
            ENGLISH, original, (primary, alternate), validate_leg=lambda *args: True,
            validate_document=lambda *args: True,
            cache_reader=StrictLegCacheReader(lookup, "c"*64, "d"*64))
        self.assertEqual(result.cues, (replace(original[0], text="<i>أهلا</i>\n- شكرا"),))
        self.assertEqual(result.route[-1].engine_reference, "argos:" + "b"*64)
        primary.translate_bounded_batch.assert_called_once()
        alternate.translate_bounded_batch.assert_called_once()
