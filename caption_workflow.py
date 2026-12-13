"""Inactive, immutable workflow contract for strict ready-caption requests.

A transition records the caller's observed evidence; it does not perform
discovery, authorization, inference or delivery. Existing live paths are
unchanged. Only diagnostic_fields() is approved for diagnostic serialization.
"""
from dataclasses import dataclass, field, replace
from enum import Enum

from language_policy import STRICT_POLICY
from media_contracts import (MediaIdentity, CaptionCandidate, ValidatedArtifact,
                             EvidenceStatus, SourceStatus)
from translation_capability import strict_caption_legs


class Discovery(str, Enum):
    PENDING = "pending"
    COMPLETE = "complete"
    INCOMPLETE = "incomplete"


class Stage(str, Enum):
    DISCOVERY = "discovery"
    RANKING = "ranking"
    VALIDATING = "validating"
    TRANSLATING = "translating"
    FINAL_VALIDATION = "final_validation"
    DELIVERY = "delivery"
    DELIVERY_RETRY = "delivery_retry"
    SUCCESS = "success"
    NO_MATCH = "no_match"
    EXHAUSTED = "exhausted"
    INCOMPLETE = "incomplete"
    FAILED = "failed"
    CANCELLED = "cancelled"


TERMINAL = frozenset((Stage.SUCCESS, Stage.NO_MATCH, Stage.EXHAUSTED,
                      Stage.INCOMPLETE, Stage.FAILED, Stage.CANCELLED))
ATTEMPT_STAGES = frozenset((Stage.VALIDATING, Stage.TRANSLATING, Stage.FINAL_VALIDATION))
DELIVERY_STAGES = frozenset((Stage.DELIVERY, Stage.DELIVERY_RETRY, Stage.SUCCESS))


def _language_key(language):
    return language.code, language.script, language.region


def strict_artifact_ready(artifact):
    """Check complete Arabic artifact and exact planned leg provenance.

    The caller still must verify bytes/digest, semantic language, timing,
    identity, access, model approval and actual completeness independently.
    This structural gate never treats an intermediate as a final result.
    """
    if (not isinstance(artifact, ValidatedArtifact)
            or artifact.candidate.policy != STRICT_POLICY
            or artifact.completeness is not SourceStatus.COMPLETE
            or artifact.language.group != "ar"
            or artifact.language.script not in ("", "Arab")):
        return False
    expected = strict_caption_legs(artifact.candidate.language)
    actual = tuple((_language_key(leg.source), _language_key(leg.target))
                   for leg in artifact.route)
    planned = tuple((_language_key(leg.source), _language_key(leg.target))
                    for leg in expected)
    return actual == planned


@dataclass(frozen=True)
class CaptionWorkflow:
    identity: MediaIdentity = field(repr=False)
    stage: Stage = Stage.DISCOVERY
    discovery: Discovery = Discovery.PENDING
    attempts: int = 0
    candidate: CaptionCandidate | None = field(default=None, repr=False)
    artifact: ValidatedArtifact | None = field(default=None, repr=False)

    def __post_init__(self):
        if (not isinstance(self.identity, MediaIdentity)
                or not isinstance(self.stage, Stage)
                or not isinstance(self.discovery, Discovery)
                or type(self.attempts) is not int or not 0 <= self.attempts <= 10_000_000):
            raise ValueError("Invalid workflow evidence")
        if self.stage is Stage.DISCOVERY and (self.discovery is not Discovery.PENDING or self.attempts):
            raise ValueError("Discovery not started")
        if self.stage in (Stage.RANKING, *ATTEMPT_STAGES, *DELIVERY_STAGES,
                          Stage.NO_MATCH, Stage.EXHAUSTED) and self.discovery is Discovery.PENDING:
            raise ValueError("Discovery outcome required")
        if self.stage in ATTEMPT_STAGES | DELIVERY_STAGES:
            if (not isinstance(self.candidate, CaptionCandidate)
                    or self.candidate.identity != self.identity
                    or self.candidate.policy != STRICT_POLICY
                    or self.candidate.source_status not in (SourceStatus.COMPLETE, SourceStatus.PARTIAL)
                    or (self.candidate.source_status is SourceStatus.PARTIAL
                        and self.discovery is Discovery.COMPLETE)
                    or self.candidate.release_status is EvidenceStatus.CONFLICT
                    or self.candidate.duration.status is EvidenceStatus.CONFLICT
                    or not self.attempts):
                raise ValueError("Candidate evidence required")
        elif self.candidate is not None:
            raise ValueError("Unexpected candidate evidence")
        if self.stage in DELIVERY_STAGES:
            if not strict_artifact_ready(self.artifact) or self.artifact.candidate != self.candidate:
                raise ValueError("Final artifact evidence required")
        elif self.artifact is not None:
            raise ValueError("Unexpected artifact evidence")
        if self.stage in (Stage.NO_MATCH, Stage.EXHAUSTED) and self.discovery is not Discovery.COMPLETE:
            raise ValueError("Complete search required")
        if self.stage is Stage.NO_MATCH and self.attempts:
            raise ValueError("Attempts contradict no match")
        if self.stage is Stage.EXHAUSTED and not self.attempts:
            raise ValueError("No attempts to exhaust")

    def _require(self, *stages):
        if self.stage not in stages:
            raise ValueError("Invalid workflow transition")

    def discovered(self, outcome):
        self._require(Stage.DISCOVERY)
        if not isinstance(outcome, Discovery) or outcome is Discovery.PENDING:
            raise ValueError("Explicit discovery outcome required")
        return replace(self, stage=Stage.RANKING, discovery=outcome)

    def select(self, candidate):
        """Caller must have admitted and ranked this candidate."""
        self._require(Stage.RANKING)
        return replace(self, stage=Stage.VALIDATING, candidate=candidate,
                       attempts=self.attempts + 1)

    def validated(self):
        self._require(Stage.VALIDATING)
        # Arabic pass-through must not invoke a translation engine.
        stage = (Stage.FINAL_VALIDATION if not strict_caption_legs(self.candidate.language)
                 else Stage.TRANSLATING)
        return replace(self, stage=stage)

    def translated(self):
        self._require(Stage.TRANSLATING)
        return replace(self, stage=Stage.FINAL_VALIDATION)

    def reject_candidate(self):
        """Recoverable failure; return to caller's ranked inventory."""
        self._require(*ATTEMPT_STAGES)
        return replace(self, stage=Stage.RANKING, candidate=None)

    def finish_inventory(self):
        self._require(Stage.RANKING)
        stage = (Stage.INCOMPLETE if self.discovery is not Discovery.COMPLETE
                 else Stage.EXHAUSTED if self.attempts else Stage.NO_MATCH)
        return replace(self, stage=stage)

    def budget_exhausted(self):
        self._require(Stage.DISCOVERY, Stage.RANKING, *ATTEMPT_STAGES)
        return replace(self, stage=Stage.INCOMPLETE, candidate=None,
                       discovery=Discovery.INCOMPLETE)

    def final_validated(self, artifact):
        self._require(Stage.FINAL_VALIDATION)
        return replace(self, stage=Stage.DELIVERY, artifact=artifact)

    def delivery_failed(self):
        self._require(Stage.DELIVERY)
        # Retain the same artifact. The outbox/ack policy remains external;
        # this state alone never authorizes re-sending a document.
        return replace(self, stage=Stage.DELIVERY_RETRY)

    def retry_delivery(self):
        self._require(Stage.DELIVERY_RETRY)
        return replace(self, stage=Stage.DELIVERY)

    def delivered(self):
        self._require(Stage.DELIVERY)
        return replace(self, stage=Stage.SUCCESS)

    def fail(self):
        if self.stage in TERMINAL:
            raise ValueError("Terminal workflow")
        return replace(self, stage=Stage.FAILED, candidate=None, artifact=None)

    def cancel(self):
        if self.stage in TERMINAL:
            raise ValueError("Terminal workflow")
        return replace(self, stage=Stage.CANCELLED, candidate=None, artifact=None)

    def diagnostic_fields(self):
        return {"path": self.identity.path.value, "stage": self.stage.value,
                "discovery": self.discovery.value, "attempts": self.attempts,
                "policy": STRICT_POLICY}
