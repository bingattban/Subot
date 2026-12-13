"""Offline workflow transition and strict delivery-gate qualification."""
from dataclasses import FrozenInstanceError, replace
from unittest import TestCase
import json

from caption_workflow import CaptionWorkflow, Discovery, Stage, strict_artifact_ready
from language_policy import LEGACY_POLICY
from media_contracts import (CaptionCandidate, CaptionFormat, CandidateKind,
                             DurationEvidence, EvidenceStatus as E, MediaIdentity,
                             RequestPath, RouteLeg, SourceStatus, ValidatedArtifact)
from providers import strict_language_evidence
from runtime_safety import FINGERPRINT_FILES
from tools.publish_space import MANAGED
from translation_capability import ARABIC, ENGLISH, strict_caption_legs


class WorkflowTests(TestCase):
    def setUp(self):
        self.identity = MediaIdentity(RequestPath.VIDEO, "private-identity", E.VERIFIED)
        self.initial = CaptionWorkflow(self.identity)

    def candidate(self, code="fr", **changes):
        args = dict(identity=self.identity, source_id="private-source", track_id="private-track",
                    language=strict_language_evidence(code), kind=CandidateKind.HUMAN,
                    format=CaptionFormat.SRT, release_status=E.VERIFIED,
                    duration=DurationEvidence(E.VERIFIED, 60),
                    source_status=SourceStatus.COMPLETE)
        args.update(changes)
        return CaptionCandidate(**args)

    def artifact(self, candidate, **changes):
        route = tuple(RouteLeg(x.source, x.target, "private-engine")
                      for x in strict_caption_legs(candidate.language))
        args = dict(candidate=candidate, sha256="a"*64, cue_count=3,
                    language=ARABIC if route else candidate.language,
                    route=route, completeness=SourceStatus.COMPLETE)
        args.update(changes)
        return ValidatedArtifact(**args)

    def final(self, candidate, outcome=Discovery.COMPLETE):
        state = self.initial.discovered(outcome).select(candidate).validated()
        return state.translated() if state.stage is Stage.TRANSLATING else state

    def test_arabic_bypasses_translation(self):
        candidate = self.candidate("ar-SA")
        state = self.initial.discovered(Discovery.COMPLETE).select(candidate).validated()
        self.assertIs(state.stage, Stage.FINAL_VALIDATION)
        with self.assertRaises(ValueError):
            state.translated()
        self.assertIs(state.final_validated(self.artifact(candidate)).delivered().stage, Stage.SUCCESS)

    def test_english_one_leg_and_foreign_two_legs(self):
        for code, count in (("en", 1), ("fr", 2), ("zh-Hant", 2), ("tl", 2)):
            with self.subTest(code=code):
                candidate = self.candidate(code)
                state = self.initial.discovered(Discovery.COMPLETE).select(candidate).validated()
                self.assertIs(state.stage, Stage.TRANSLATING)
                artifact = self.artifact(candidate)
                self.assertEqual(len(artifact.route), count)
                with self.assertRaises(ValueError):
                    state.final_validated(artifact)
                self.assertIs(state.translated().final_validated(artifact).delivered().stage, Stage.SUCCESS)

    def test_direct_foreign_to_arabic_rejected(self):
        candidate = self.candidate()
        artifact = self.artifact(candidate, route=(RouteLeg(candidate.language, ARABIC, "direct"),))
        self.assertFalse(strict_artifact_ready(artifact))
        with self.assertRaises(ValueError):
            self.final(candidate).final_validated(artifact)

    def test_english_intermediate_never_final(self):
        candidate = self.candidate()
        artifact = self.artifact(candidate, language=ENGLISH,
                                 route=(RouteLeg(candidate.language, ENGLISH, "first"),))
        self.assertFalse(strict_artifact_ready(artifact))
        with self.assertRaises(ValueError):
            self.final(candidate).final_validated(artifact)

    def test_partial_artifact_and_legacy_policy_rejected(self):
        candidate = self.candidate()
        partial = self.artifact(candidate, completeness=SourceStatus.PARTIAL)
        self.assertFalse(strict_artifact_ready(partial))
        with self.assertRaises(ValueError):
            self.final(candidate).final_validated(partial)
        legacy = replace(candidate, policy=LEGACY_POLICY)
        self.assertFalse(strict_artifact_ready(self.artifact(legacy)))
        with self.assertRaises(ValueError):
            self.initial.discovered(Discovery.COMPLETE).select(legacy)

    def test_identity_and_candidate_binding(self):
        candidate = self.candidate()
        foreign = self.candidate(identity=MediaIdentity(RequestPath.VIDEO, "other", E.VERIFIED))
        with self.assertRaises(ValueError):
            self.initial.discovered(Discovery.COMPLETE).select(foreign)
        other = replace(candidate, track_id="different-track")
        with self.assertRaises(ValueError):
            self.final(candidate).final_validated(self.artifact(other))

    def test_recoverable_candidate_rejection_and_exhaustion(self):
        state = self.initial.discovered(Discovery.COMPLETE).select(self.candidate())
        state = state.reject_candidate()
        self.assertIs(state.stage, Stage.RANKING)
        self.assertEqual(state.attempts, 1)
        state = state.select(self.candidate("en")).validated().reject_candidate()
        self.assertEqual(state.attempts, 2)
        self.assertIs(state.finish_inventory().stage, Stage.EXHAUSTED)

    def test_no_match_requires_complete_discovery(self):
        self.assertIs(self.initial.discovered(Discovery.COMPLETE).finish_inventory().stage, Stage.NO_MATCH)
        partial = self.initial.discovered(Discovery.INCOMPLETE)
        self.assertIs(partial.finish_inventory().stage, Stage.INCOMPLETE)
        self.assertIs(partial.select(self.candidate()).reject_candidate().finish_inventory().stage, Stage.INCOMPLETE)

    def test_partial_source_cannot_claim_complete_discovery(self):
        candidate = self.candidate(source_status=SourceStatus.PARTIAL)
        with self.assertRaises(ValueError):
            self.initial.discovered(Discovery.COMPLETE).select(candidate)
        state = self.final(candidate, Discovery.INCOMPLETE)
        result = state.final_validated(self.artifact(candidate)).delivered()
        self.assertIs(result.discovery, Discovery.INCOMPLETE)
        self.assertIs(result.stage, Stage.SUCCESS)

    def test_budget_and_cancellation_are_terminal(self):
        state = self.initial.discovered(Discovery.COMPLETE).select(self.candidate())
        capped = state.budget_exhausted()
        self.assertIs(capped.stage, Stage.INCOMPLETE)
        self.assertIs(capped.discovery, Discovery.INCOMPLETE)
        for terminal in (capped, state.cancel(), state.fail()):
            with self.assertRaises(ValueError):
                terminal.cancel()
            with self.assertRaises(ValueError):
                terminal.select(self.candidate())

    def test_delivery_retry_keeps_exact_artifact(self):
        candidate = self.candidate()
        artifact = self.artifact(candidate)
        state = self.final(candidate, Discovery.INCOMPLETE).final_validated(artifact)
        retry = state.delivery_failed()
        self.assertIs(retry.stage, Stage.DELIVERY_RETRY)
        self.assertIs(retry.artifact, artifact)
        self.assertIs(retry.discovery, Discovery.INCOMPLETE)
        with self.assertRaises(ValueError):
            retry.delivered()
        self.assertIs(retry.retry_delivery().delivered().stage, Stage.SUCCESS)

    def test_invalid_transition_privacy_and_immutability(self):
        with self.assertRaises(ValueError):
            self.initial.discovered(Discovery.PENDING)
        with self.assertRaises(ValueError):
            self.initial.delivered()
        state = self.final(self.candidate())
        with self.assertRaises(FrozenInstanceError):
            state.attempts = 0
        self.assertNotIn("private-", repr(state))
        self.assertNotIn("private-", json.dumps(state.diagnostic_fields()))
        with self.assertRaises(ValueError):
            replace(state, attempts=0)

    def test_source_manifest_and_separate_movie_identity(self):
        self.assertIn("caption_workflow.py", MANAGED)
        self.assertIn("caption_workflow.py", FINGERPRINT_FILES)
        movie = MediaIdentity(RequestPath.MOVIE, "private-movie", E.VERIFIED)
        initial = CaptionWorkflow(movie)
        self.assertEqual(initial.diagnostic_fields()["path"], "movie")
        with self.assertRaises(ValueError):
            initial.discovered(Discovery.COMPLETE).select(self.candidate())
