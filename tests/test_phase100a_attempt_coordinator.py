"""Offline orchestration tests; callbacks are synthetic, not engine approval."""
from dataclasses import replace
from unittest import TestCase
from unittest.mock import Mock

from caption_workflow import (CandidateRejected, Discovery, Stage,
                              MAX_ATTEMPT_INVENTORY, coordinate_caption_attempts)
from media_contracts import (CaptionCandidate, CaptionFormat, CandidateKind,
                             DurationEvidence, EvidenceStatus, MediaIdentity,
                             RankingEvidence, RequestPath, RouteLeg, SourceStatus,
                             ValidatedArtifact)
from providers import strict_language_evidence
from translation_capability import strict_caption_legs


def row(identity, tag, track, source="a", kind=CandidateKind.UNKNOWN,
        status=SourceStatus.COMPLETE, downloads=0):
    candidate = CaptionCandidate(identity, source, track, strict_language_evidence(tag),
                                 kind, CaptionFormat.SRT, EvidenceStatus.VERIFIED,
                                 DurationEvidence(EvidenceStatus.VERIFIED, 60),
                                 status)
    return RankingEvidence(candidate, 0, EvidenceStatus.VERIFIED, False, downloads)


def artifact(candidate, payload):
    legs = strict_caption_legs(candidate.language)
    return ValidatedArtifact(candidate, "a" * 64, 1,
                             legs[-1].target if legs else candidate.language,
                             tuple(RouteLeg(x.source, x.target, "fixture") for x in legs),
                             SourceStatus.COMPLETE)


class AttemptCoordinatorTests(TestCase):
    def setUp(self):
        self.identity = MediaIdentity(RequestPath.VIDEO, "fixture-private-job",
                                      EvidenceStatus.VERIFIED)
        self.validate = Mock(return_value="fixture-private-payload")
        self.translate = Mock(return_value="fixture-private-translation")
        self.finalize = Mock(side_effect=artifact)

    def run_rows(self, rows=(), sources=("a",), reports=None, **kwargs):
        if reports is None:
            reports = tuple((x, SourceStatus.COMPLETE) for x in sources)
        return coordinate_caption_attempts(self.identity, tuple(rows), sources, reports,
                                           validate=self.validate, translate=self.translate,
                                           finalize=self.finalize, **kwargs)

    def test_arabic_automatic_wins_no_inference_both_paths(self):
        for path in RequestPath:
            with self.subTest(path=path):
                self.setUp()
                self.identity = replace(self.identity, path=path)
                en = row(self.identity, "en", "en", kind=CandidateKind.HUMAN)
                ar = row(self.identity, "ar", "ar", kind=CandidateKind.AUTOMATIC)
                result = self.run_rows((en, ar))
                self.assertIs(result.workflow.stage, Stage.DELIVERY)
                self.assertEqual(result.workflow.candidate, ar.candidate)
                self.assertEqual(result.workflow.attempts, 1)
                self.validate.assert_called_once_with(ar.candidate)
                self.translate.assert_not_called()
                self.finalize.assert_called_once_with(ar.candidate, "fixture-private-payload")

    def test_validation_failure_then_same_language_alternate(self):
        a = row(self.identity, "en", "first", downloads=10)
        b = row(self.identity, "en", "second", source="b")
        c = row(self.identity, "fr", "third")
        self.validate.side_effect = [CandidateRejected("private reason"), "ok"]
        result = self.run_rows((c, b, a), sources=("a", "b"))
        self.assertEqual(result.workflow.candidate, b.candidate)
        self.assertEqual(result.failed, 1)
        self.assertFalse(result.lower_language_fallback)
        self.assertEqual([x.args[0] for x in self.validate.call_args_list],
                         [a.candidate, b.candidate])

    def test_translation_failure_then_same_language_before_fallback(self):
        a = row(self.identity, "fr", "first", downloads=10)
        b = row(self.identity, "fr", "second")
        c = row(self.identity, "de", "third")
        self.translate.side_effect = [CandidateRejected(), "ok"]
        result = self.run_rows((c, b, a))
        self.assertEqual(result.workflow.candidate, b.candidate)
        self.assertEqual(result.failed, 1)
        self.assertFalse(result.lower_language_fallback)
        self.assertEqual([(x.source.code, x.target.code)
                          for x in self.translate.call_args.args[2]],
                         [("fr", "en"), ("en", "ar")])

    def test_lower_language_fallback_is_explicit(self):
        a = row(self.identity, "en", "first")
        b = row(self.identity, "fr", "second")
        self.validate.side_effect = [CandidateRejected(), "ok"]
        result = self.run_rows((b, a))
        self.assertTrue(result.lower_language_fallback)
        self.assertEqual(result.workflow.candidate, b.candidate)
        self.assertTrue(result.diagnostic_fields()["alternate_candidate"])

    def test_provider_fairness_preserves_provenance_and_language(self):
        a1 = row(self.identity, "ar", "a1", kind=CandidateKind.HUMAN, downloads=100)
        a2 = row(self.identity, "ar", "a2", kind=CandidateKind.HUMAN, downloads=90)
        b = row(self.identity, "ar", "b", source="b", kind=CandidateKind.HUMAN)
        auto = row(self.identity, "ar", "auto", kind=CandidateKind.AUTOMATIC)
        en = row(self.identity, "en", "en", kind=CandidateKind.HUMAN)
        self.validate.side_effect = CandidateRejected()
        result = self.run_rows((en, auto, a2, b, a1), sources=("a", "b"))
        self.assertIs(result.workflow.stage, Stage.EXHAUSTED)
        self.assertEqual([x.args[0] for x in self.validate.call_args_list],
                         [x.candidate for x in (a1, b, a2, auto, en)])

    def test_missing_partial_unavailable_and_rejected_coverage(self):
        en = row(self.identity, "en", "en")
        for status in (None, SourceStatus.PARTIAL, SourceStatus.UNAVAILABLE, SourceStatus.REJECTED):
            reports = (("a", SourceStatus.COMPLETE),)
            if status is not None:
                reports += (("b", status),)
            result = self.run_rows((en,), sources=("a", "b"), reports=reports)
            self.assertIs(result.workflow.discovery, Discovery.INCOMPLETE)
            self.assertIs(result.workflow.stage, Stage.DELIVERY)
            counts = result.diagnostic_fields()["source_counts"]
            self.assertEqual(counts["complete"], 1)
            self.assertEqual(counts[status.value if status else "missing"], 1)
        result = self.run_rows((), sources=(), reports=())
        self.assertIs(result.workflow.stage, Stage.INCOMPLETE)

    def test_empty_complete_distinct_from_failed_and_budget_limited(self):
        self.assertIs(self.run_rows().workflow.stage, Stage.NO_MATCH)
        a = row(self.identity, "ar", "a")
        b = row(self.identity, "en", "b")
        self.validate.side_effect = CandidateRejected()
        limited = self.run_rows((b, a), max_attempts=1)
        self.assertIs(limited.workflow.stage, Stage.INCOMPLETE)
        self.assertIs(limited.workflow.discovery, Discovery.INCOMPLETE)
        self.assertEqual(limited.workflow.attempts, 1)
        exact = self.run_rows((a,), max_attempts=1)
        self.assertIs(exact.workflow.stage, Stage.EXHAUSTED)
        self.assertEqual(exact.failed, 1)

    def test_invalid_artifact_retries_without_delivery(self):
        a = row(self.identity, "en", "a")
        b = row(self.identity, "fr", "b")
        self.finalize.side_effect = [replace(artifact(a.candidate, ""), completeness=SourceStatus.PARTIAL),
                                    artifact(b.candidate, "")]
        result = self.run_rows((a, b))
        self.assertIs(result.workflow.stage, Stage.DELIVERY)
        self.assertEqual(result.failed, 1)
        self.assertEqual(result.workflow.artifact.candidate, b.candidate)

    def test_wrong_candidate_artifact_is_not_accepted(self):
        a = row(self.identity, "ar", "a")
        b = row(self.identity, "ar", "b")
        self.finalize.side_effect = [artifact(b.candidate, ""), artifact(b.candidate, "")]
        result = self.run_rows((a, b))
        self.assertEqual(result.failed, 1)
        self.assertEqual(result.workflow.candidate, b.candidate)

    def test_cancellation_after_validation_prevents_translation(self):
        en = row(self.identity, "en", "en")
        cancelled = Mock(return_value=False)
        def validate(candidate):
            cancelled.return_value = True
            return "ok"
        self.validate.side_effect = validate
        result = self.run_rows((en,), cancelled=cancelled)
        self.assertIs(result.workflow.stage, Stage.CANCELLED)
        self.translate.assert_not_called()
        self.finalize.assert_not_called()

    def test_unexpected_internal_error_does_not_claim_exhaustion(self):
        a = row(self.identity, "ar", "a")
        b = row(self.identity, "en", "b")
        self.validate.side_effect = RuntimeError("fixture-private-error")
        result = self.run_rows((a, b))
        self.assertIs(result.workflow.stage, Stage.FAILED)
        self.assertEqual(self.validate.call_count, 1)
        self.assertNotIn("fixture-private", repr(result))
        self.assertNotIn("fixture-private", repr(result.diagnostic_fields()))

    def test_exact_duplicate_not_repeated_and_conflicting_duplicate_rejected(self):
        a = row(self.identity, "ar", "a")
        self.validate.side_effect = CandidateRejected()
        result = self.run_rows((a, a))
        self.assertEqual(result.workflow.attempts, 1)
        with self.assertRaisesRegex(ValueError, "Conflicting duplicate evidence"):
            self.run_rows((a, replace(a, downloads=1)))

    def test_context_bounds_and_inconsistent_source_fail_before_callbacks(self):
        a = row(self.identity, "ar", "a")
        wrong = row(replace(self.identity, reference="other"), "ar", "b")
        for rows, reports in (((wrong,), (("a", SourceStatus.COMPLETE),)),
                              ((a,), (("a", SourceStatus.PARTIAL),)),
                              ((a,), (("a", SourceStatus.COMPLETE), ("a", SourceStatus.COMPLETE))),
                              ((a,) * (MAX_ATTEMPT_INVENTORY + 1), (("a", SourceStatus.COMPLETE),))):
            with self.assertRaises(ValueError):
                self.run_rows(rows, reports=reports)
        self.validate.assert_not_called()
