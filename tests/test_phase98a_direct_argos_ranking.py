"""Offline direct-package and deterministic ranking qualification."""
from dataclasses import replace
from threading import RLock
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from language_policy import LEGACY_POLICY
from media_contracts import (CaptionCandidate, CaptionFormat, CandidateKind,
                             DurationEvidence, EvidenceStatus as E, MediaIdentity,
                             RankingEvidence, RequestPath, SourceStatus,
                             rank_admitted_candidates)
from providers import strict_language_evidence
from translation_capability import (ARABIC, ENGLISH, ArgosCapability,
                                    CapabilityStatus as S, Cue, LegRequest)


class FakePackageTranslation:
    """Only a test stand-in for the pinned local Argos class."""
    def __init__(self, source, target):
        self.from_lang = SimpleNamespace(code=source)
        self.to_lang = SimpleNamespace(code=target)
        self.pkg = SimpleNamespace(from_code=source, to_code=target)
        self.translate = Mock(side_effect=["First fixture.", "Second fixture."])


class DirectArgosTests(TestCase):
    def setUp(self):
        self.fr = strict_language_evidence("fr")
        self.translator = FakePackageTranslation("fr", "en")
        self.revision = Mock(return_value="a" * 64)
        self.validator = Mock(return_value=True)
        self.cues = (Cue(1, 0, 300, "Premier exemple."), Cue(2, 500, 900, "Deuxieme exemple."))
        self.patcher = patch("translation_capability._argos_package_type", return_value=FakePackageTranslation)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def adapter(self, **kw):
        args = dict(approved_leg=LegRequest(self.fr, ENGLISH), approved_revision="a" * 64,
                    revision_for_package=self.revision, validate=self.validator, lock=RLock())
        args.update(kw)
        return ArgosCapability(self.translator, **args)

    def test_direct_first_leg_cues_and_revision(self):
        result = self.adapter().translate_bounded_batch(self.fr, ENGLISH, self.cues)
        self.assertIs(result.status, S.OK)
        self.assertEqual((result.engine, result.revision), ("argos", "a" * 64))
        self.assertEqual([(c.cue_id, c.start_ms, c.end_ms) for c in result.cues],
                         [(c.cue_id, c.start_ms, c.end_ms) for c in self.cues])
        self.assertEqual([c.text for c in result.cues], ["First fixture.", "Second fixture."])
        self.assertEqual(self.validator.call_count, 2)
        self.assertNotIn("First fixture.", repr(result))

    def test_second_leg_and_wrong_target(self):
        self.translator = FakePackageTranslation("en", "ar")
        adapter = self.adapter(approved_leg=LegRequest(ENGLISH, ARABIC))
        self.assertIs(adapter.prepare(ENGLISH, ARABIC).status, S.READY)
        self.assertIs(adapter.prepare(self.fr, ARABIC).status, S.UNAVAILABLE)
        self.translator.translate.assert_not_called()

    def test_composite_and_cached_wrappers_rejected(self):
        class Composite(FakePackageTranslation):
            pass
        self.translator = Composite("fr", "en")
        self.assertIs(self.adapter().prepare(self.fr, ENGLISH).status, S.UNAVAILABLE)
        self.translator.translate.assert_not_called()
        self.translator = SimpleNamespace(underlying=FakePackageTranslation("fr", "en"))
        self.assertIs(self.adapter().prepare(self.fr, ENGLISH).status, S.UNAVAILABLE)

    def test_package_endpoints_and_approval_must_match(self):
        self.translator.pkg.to_code = "ar"
        self.assertIs(self.adapter().prepare(self.fr, ENGLISH).status, S.UNQUALIFIED)
        self.translator.pkg.to_code = "en"
        self.assertIs(self.adapter(approved_revision="b" * 64).prepare(self.fr, ENGLISH).status,
                      S.UNQUALIFIED)
        self.assertIs(self.adapter().prepare(strict_language_evidence("fr-CA"), ENGLISH).status,
                      S.UNQUALIFIED)
        self.translator.translate.assert_not_called()

    def test_invalid_output_and_changed_revision_atomic_failure(self):
        self.validator.side_effect = [True, False]
        result = self.adapter().translate_bounded_batch(self.fr, ENGLISH, self.cues)
        self.assertIs(result.status, S.INVALID_OUTPUT)
        self.assertEqual(result.cues, ())
        self.validator.side_effect = None
        self.translator.translate.side_effect = ["First fixture.", "Second fixture."]
        self.revision.side_effect = ["a" * 64, "b" * 64]
        result = self.adapter().translate_bounded_batch(self.fr, ENGLISH, self.cues)
        self.assertIs(result.status, S.INVALID_OUTPUT)
        self.assertEqual(result.cues, ())

    def test_bad_batch_and_engine_exception(self):
        adapter = self.adapter()
        self.assertIs(adapter.translate_bounded_batch(self.fr, ENGLISH, ()).status, S.INVALID_INPUT)
        self.translator.translate.assert_not_called()
        self.translator.translate.side_effect = RuntimeError("private fixture")
        result = adapter.translate_bounded_batch(self.fr, ENGLISH, self.cues)
        self.assertIs(result.status, S.ENGINE_FAILED)
        self.assertNotIn("private fixture", repr(result))

    def test_missing_optional_library(self):
        with patch("translation_capability._argos_package_type", side_effect=ImportError):
            self.assertIs(self.adapter().prepare(self.fr, ENGLISH).status, S.UNAVAILABLE)


class CandidateRankingTests(TestCase):
    def setUp(self):
        self.identity = MediaIdentity(RequestPath.MOVIE, "fixture", E.VERIFIED)

    def row(self, code="en", kind=CandidateKind.HUMAN, track="track", release="release",
            source_order=0, timing=E.UNKNOWN, hi=False, downloads=0,
            release_status=E.UNKNOWN, source_status=SourceStatus.COMPLETE):
        candidate = CaptionCandidate(self.identity, "source", track,
                                     strict_language_evidence(code), kind, CaptionFormat.SRT,
                                     release_status, DurationEvidence(E.NOT_APPLICABLE),
                                     source_status, release)
        return RankingEvidence(candidate, source_order, timing, hi, downloads)

    def test_language_first_even_against_all_tie_breaks(self):
        higher = self.row("ar", CandidateKind.AUTOMATIC, hi=True)
        lower = self.row("en", downloads=999, timing=E.VERIFIED, release_status=E.VERIFIED)
        self.assertEqual(rank_admitted_candidates((lower, higher)), (higher, lower))

    def test_same_language_evidence_and_quality_order(self):
        rows = (self.row(track="human", hi=True),
                self.row(track="release", release_status=E.VERIFIED),
                self.row(track="timing", timing=E.VERIFIED),
                self.row(track="popular", downloads=30),
                self.row(track="source", source_order=2),
                self.row(track="auto", kind=CandidateKind.AUTOMATIC),
                self.row(track="unknown", kind=CandidateKind.UNKNOWN))
        expected = ["release", "timing", "popular", "source", "human", "auto", "unknown"]
        self.assertEqual([row.candidate.track_id for row in rank_admitted_candidates(rows)], expected)
        self.assertEqual(rank_admitted_candidates(rows), rank_admitted_candidates(rows[::-1]))

    def test_other_group_uses_quality_before_language_and_preserves_editions(self):
        first = self.row("pt", downloads=10, release="one")
        second = self.row("pt", downloads=10, release="two")
        third = self.row("eo", downloads=1)
        result = rank_admitted_candidates((third, second, first))
        self.assertEqual(result, (first, second, third))
        self.assertEqual(len(result), 3)

    def test_partial_source_retained_without_claiming_complete(self):
        row = self.row(source_status=SourceStatus.PARTIAL)
        self.assertEqual(rank_admitted_candidates((row,))[0].candidate.source_status, SourceStatus.PARTIAL)
        for status in (SourceStatus.REJECTED, SourceStatus.UNAVAILABLE):
            with self.assertRaises(ValueError):
                self.row(source_status=status)

    def test_conflicts_bad_evidence_and_mixed_identity_rejected(self):
        for kw in (dict(timing=E.CONFLICT), dict(release_status=E.CONFLICT),
                   dict(source_order=-1), dict(downloads=True), dict(hi=1)):
            with self.subTest(kw=kw), self.assertRaises(ValueError):
                self.row(**kw)
        row = self.row()
        with self.assertRaises(ValueError):
            replace(row, candidate=replace(row.candidate, policy=LEGACY_POLICY))
        other = replace(row, candidate=replace(row.candidate,
                        identity=MediaIdentity(RequestPath.MOVIE, "other", E.VERIFIED)))
        with self.assertRaises(ValueError):
            rank_admitted_candidates((row, other))
