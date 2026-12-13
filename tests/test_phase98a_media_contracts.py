"""Offline shape, immutability and allowlisted diagnostics for 98A contracts."""
from dataclasses import FrozenInstanceError, replace
import json
from unittest import TestCase

from language_policy import LanguageEvidence, STRICT_POLICY, LEGACY_POLICY
from media_contracts import (RequestPath, SourceStatus, EvidenceStatus, CandidateKind,
                             CaptionFormat, MediaIdentity, DurationEvidence,
                             CaptionCandidate, RouteLeg, ValidatedArtifact)
from providers import strict_language_evidence
from runtime_safety import FINGERPRINT_FILES
from tools.publish_space import MANAGED


class MediaContractTests(TestCase):
    def setUp(self):
        self.identity = MediaIdentity(RequestPath.VIDEO, "private-media", EvidenceStatus.VERIFIED)
        self.fr = strict_language_evidence("fr-CA")
        self.en = strict_language_evidence("en")
        self.ar = strict_language_evidence("ar")
        self.candidate = CaptionCandidate(
            self.identity, "private-source", "private-track", self.fr,
            CandidateKind.HUMAN, CaptionFormat.SRT, EvidenceStatus.UNKNOWN,
            DurationEvidence(EvidenceStatus.VERIFIED, 600), SourceStatus.PARTIAL,
            "private-release")
        self.route = (RouteLeg(self.fr, self.en, "private-engine-one"),
                      RouteLeg(self.en, self.ar, "private-engine-two"))

    def artifact(self, **changes):
        values = dict(candidate=self.candidate, sha256="a" * 64, cue_count=10,
                      language=self.ar, route=self.route, completeness=SourceStatus.COMPLETE)
        values.update(changes)
        return ValidatedArtifact(**values)

    def test_both_paths_and_legacy_namespace(self):
        movie = MediaIdentity(RequestPath.MOVIE, "private-movie", EvidenceStatus.VERIFIED)
        item = replace(self.candidate, identity=movie, policy=LEGACY_POLICY,
                       duration=DurationEvidence(EvidenceStatus.NOT_APPLICABLE))
        self.assertEqual(item.diagnostic_fields()["path"], "movie")
        self.assertEqual(item.diagnostic_fields()["policy"], LEGACY_POLICY)
        self.assertEqual(self.candidate.policy, STRICT_POLICY)

    def test_frozen_nested_records(self):
        for obj, field, value in ((self.candidate, "track_id", "changed"),
                                  (self.identity, "reference", "changed"),
                                  (self.fr, "group", "ar"),
                                  (self.artifact(), "cue_count", 1),
                                  (self.route[0], "engine_reference", "changed")):
            with self.subTest(field=field), self.assertRaises(FrozenInstanceError):
                setattr(obj, field, value)

    def test_diagnostics_exclude_internal_references(self):
        artifact = self.artifact()
        rendered = json.dumps(artifact.diagnostic_fields())
        for secret in ("private-", "fr-CA", "a" * 64):
            self.assertNotIn(secret, rendered)
            self.assertNotIn(secret, repr(artifact))
        self.assertEqual(artifact.diagnostic_fields()["legs"], 2)
        self.assertEqual(artifact.diagnostic_fields()["source_status"], "partial")
        self.assertEqual(artifact.diagnostic_fields()["artifact_completeness"], "complete")
        snapshot = artifact.diagnostic_fields()
        snapshot["group"] = "changed"
        self.assertEqual(artifact.diagnostic_fields()["group"], "fr")

    def test_identity_requires_verified_evidence(self):
        for status in (EvidenceStatus.UNKNOWN, EvidenceStatus.CONFLICT, "verified"):
            with self.assertRaises(ValueError):
                MediaIdentity(RequestPath.VIDEO, "fixture", status)
        with self.assertRaises(ValueError):
            MediaIdentity("video", "fixture", EvidenceStatus.VERIFIED)

    def test_duration_shape_does_not_change_admission(self):
        for value in (None, False, 0, -1, float("nan"), float("inf"), 10**10 + 1):
            with self.subTest(value=value), self.assertRaises(ValueError):
                DurationEvidence(EvidenceStatus.VERIFIED, value)
        with self.assertRaises(ValueError):
            DurationEvidence(EvidenceStatus.UNKNOWN, 600)
        self.assertEqual(DurationEvidence(EvidenceStatus.VERIFIED, 18001).seconds, 18001)

    def test_unknown_language_and_invalid_rank_rejected(self):
        for language in (None, LanguageEvidence("und", "und", "OTHER"),
                         LanguageEvidence("fr", "fr", "ar"),
                         LanguageEvidence("zh", "zh", "zh", "private")):
            with self.subTest(language=language), self.assertRaises(ValueError):
                replace(self.candidate, language=language)

    def test_malformed_fields_are_rejected(self):
        for changes in (dict(source_id=""), dict(track_id="x" * 513),
                        dict(release_reference="bad\nvalue"), dict(format="srt"),
                        dict(kind="human"), dict(source_status="complete"),
                        dict(policy="invented")):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                replace(self.candidate, **changes)

    def test_artifact_shape_and_completeness(self):
        for changes in (dict(sha256="invalid"), dict(cue_count=True), dict(cue_count=0),
                        dict(completeness=SourceStatus.REJECTED), dict(route=list(self.route))):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.artifact(**changes)

    def test_route_continuity_preserves_script_and_region(self):
        with self.assertRaises(ValueError):
            self.artifact(route=(self.route[1], self.route[0]))
        with self.assertRaises(ValueError):
            self.artifact(route=())
        hans = strict_language_evidence("zh-Hans")
        hant = strict_language_evidence("zh-Hant")
        with self.assertRaises(ValueError):
            self.artifact(candidate=replace(self.candidate, language=hans),
                          route=(RouteLeg(hant, self.ar, "fixture"),))

    def test_arabic_pass_through_descriptor_and_legacy_direct(self):
        arabic = replace(self.candidate, language=self.ar)
        self.assertEqual(self.artifact(candidate=arabic, route=()).route, ())
        direct = self.artifact(candidate=replace(self.candidate, policy=LEGACY_POLICY),
                               route=(RouteLeg(self.fr, self.ar, "fixture"),))
        self.assertEqual(len(direct.route), 1)

    def test_managed_and_fingerprinted(self):
        self.assertIn("media_contracts.py", MANAGED)
        self.assertIn("media_contracts.py", FINGERPRINT_FILES)
