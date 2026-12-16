"""Inactive, immutable workflow contract for strict ready-caption requests.

A transition records the caller's observed evidence; it does not perform
discovery, authorization, inference or delivery. Existing live paths are
unchanged. Only diagnostic_fields() is approved for diagnostic serialization.
"""
from dataclasses import dataclass, field, replace
from enum import Enum
from collections import deque
from itertools import groupby
from contextlib import contextmanager
import hashlib
import re
from pathlib import Path

from language_policy import STRICT_POLICY
from media_contracts import (MediaIdentity, CaptionCandidate, ValidatedArtifact, RouteLeg,
                             EvidenceStatus, SourceStatus, RankingEvidence,
                             rank_admitted_candidates)
from translation_capability import (strict_caption_legs, StrictBatchResult,
                                    _document_valid, _cue_mapping)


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


# Qualification-only ceilings; no change to live request limits.
MAX_ATTEMPT_INVENTORY = 4096
MAX_ATTEMPT_SOURCES = 128


class CandidateRejected(RuntimeError):
    """Explicit recoverable candidate failure from a qualified adapter.

    Exception text is never recorded or returned by the coordinator.
    """


@dataclass(frozen=True)
class AttemptOutcome:
    workflow: CaptionWorkflow
    failed: int
    lower_language_fallback: bool = False
    coverage: tuple[tuple[str, SourceStatus | None], ...] = field(default=(), repr=False)

    def diagnostic_fields(self):
        counts = {status.value: 0 for status in SourceStatus}
        counts["missing"] = 0
        for _, status in self.coverage:
            counts[status.value if status is not None else "missing"] += 1
        return {**self.workflow.diagnostic_fields(), "failed": self.failed,
                "lower_language_fallback": self.lower_language_fallback,
                "alternate_candidate": self.workflow.attempts > 1,
                "source_counts": counts}


def _attempt_source_id(value):
    return (type(value) is str and 0 < len(value) <= 120 and bool(value.strip())
            and all(ord(c) >= 32 and ord(c) != 127 for c in value))


def _attempt_order(rows):
    """Round-robin sources within a language and provenance tier.

    Preserve the existing deterministic quality order inside each queue.
    Distinct formats, releases and track IDs are not conflated.
    """
    ranked = rank_admitted_candidates(rows)
    for _, group in groupby(ranked, key=lambda row:
                            (row.candidate.language.rank, row.candidate.kind)):
        queues = {}
        for row in group:
            queues.setdefault(row.candidate.source_id, deque()).append(row)
        while queues:
            for source in tuple(queues):
                yield queues[source].popleft()
                if not queues[source]:
                    del queues[source]


def coordinate_caption_attempts(identity, rows, expected_sources, source_reports, *,
                                validate, translate, finalize,
                                max_attempts=12, cancelled=lambda: False):
    """Inactive shared bounded coordinator for independently admitted evidence.

    The caller must enumerate the applicable sources and supply trustworthy
    coverage, access/identity/timing admission and qualified adapter callbacks.
    Missing source reports are incomplete; empty expected coverage is not
    proof of absence. No discovery, network, ASR, cache or delivery is performed
    here. Translation receives the exact required plan, but operational
    per-leg validation and engine qualification remain external.

    validate(candidate) -> validated payload
    translate(candidate, payload, planned_legs) -> translated payload
    finalize(candidate, payload) -> independently validated Arabic artifact
    CandidateRejected is recoverable; unexpected exceptions fail closed.
    Cancellation is cooperative between callbacks, not a timeout mechanism.
    """
    workflow = CaptionWorkflow(identity)
    if (type(rows) is not tuple or len(rows) > MAX_ATTEMPT_INVENTORY
            or any(not isinstance(row, RankingEvidence) for row in rows)
            or type(expected_sources) is not tuple
            or len(expected_sources) > MAX_ATTEMPT_SOURCES
            or any(not _attempt_source_id(s) for s in expected_sources)
            or len(set(expected_sources)) != len(expected_sources)
            or type(source_reports) is not tuple
            or len(source_reports) > MAX_ATTEMPT_SOURCES
            or type(max_attempts) is not int or not 1 <= max_attempts <= 50
            or not all(callable(fn) for fn in (validate, translate, finalize, cancelled))):
        raise ValueError("Invalid attempt inventory")
    if cancelled():
        return AttemptOutcome(workflow.cancel(), 0)
    reports = {}
    for report in source_reports:
        if (type(report) is not tuple or len(report) != 2
                or not _attempt_source_id(report[0])
                or report[0] not in expected_sources or report[0] in reports
                or not isinstance(report[1], SourceStatus)):
            raise ValueError("Invalid source coverage")
        reports[report[0]] = report[1]
    coverage = tuple((source, reports.get(source)) for source in expected_sources)
    # Conflicting duplicate ranking evidence is not silently promoted.
    unique = {}
    for row in rows:
        if cancelled():
            return AttemptOutcome(workflow.cancel(), 0, coverage=coverage)
        candidate = row.candidate
        if (candidate.identity != identity
                or reports.get(candidate.source_id) is not candidate.source_status):
            raise ValueError("Inconsistent attempt evidence")
        if candidate in unique and unique[candidate] != row:
            raise ValueError("Conflicting duplicate evidence")
        unique[candidate] = row
    complete = bool(expected_sources) and all(
        reports.get(source) is SourceStatus.COMPLETE for source in expected_sources)
    workflow = workflow.discovered(Discovery.COMPLETE if complete else Discovery.INCOMPLETE)
    failed = 0
    first_rank = None
    for row in _attempt_order(tuple(unique.values())):
        if cancelled():
            return AttemptOutcome(workflow.cancel(), failed, coverage=coverage)
        if workflow.attempts >= max_attempts:
            return AttemptOutcome(workflow.budget_exhausted(), failed, coverage=coverage)
        candidate = row.candidate
        if first_rank is None:
            first_rank = candidate.language.rank
        workflow = workflow.select(candidate)
        try:
            payload = validate(candidate)
            if cancelled():
                return AttemptOutcome(workflow.cancel(), failed, coverage=coverage)
            if payload is None:
                raise CandidateRejected()
            workflow = workflow.validated()
            if workflow.stage is Stage.TRANSLATING:
                payload = translate(candidate, payload, strict_caption_legs(candidate.language))
                if cancelled():
                    return AttemptOutcome(workflow.cancel(), failed, coverage=coverage)
                if payload is None:
                    raise CandidateRejected()
                workflow = workflow.translated()
            artifact = finalize(candidate, payload)
            if cancelled():
                return AttemptOutcome(workflow.cancel(), failed, coverage=coverage)
            if not strict_artifact_ready(artifact) or artifact.candidate != candidate:
                raise CandidateRejected()
            workflow = workflow.final_validated(artifact)
        except CandidateRejected:
            failed += 1
            workflow = workflow.reject_candidate()
            if cancelled():
                return AttemptOutcome(workflow.cancel(), failed, coverage=coverage)
            continue
        except Exception:
            # Do not turn an internal adapter defect into proven exhaustion.
            return AttemptOutcome(workflow.cancel() if cancelled() else workflow.fail(), failed, coverage=coverage)
        return AttemptOutcome(workflow, failed, candidate.language.rank > first_rank, coverage)
    if cancelled():
        return AttemptOutcome(workflow.cancel(), failed, coverage=coverage)
    return AttemptOutcome(workflow.finish_inventory(), failed, coverage=coverage)


@dataclass(frozen=True)
class StagedCaption:
    artifact: ValidatedArtifact
    path: Path = field(repr=False)


def _srt_stamp(milliseconds):
    hours, remaining = divmod(milliseconds, 3600000)
    minutes, remaining = divmod(remaining, 60000)
    seconds, fraction = divmod(remaining, 1000)
    if hours > 999:
        raise CandidateRejected("caption_srt_timing")
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{fraction:03d}"


def _strict_srt_bytes(cues):
    """Canonical UTF-8 SRT without silent repair or lost cue identifiers."""
    from subtitle_download import MAX_SRT
    if not _document_valid(cues):
        raise CandidateRejected("caption_srt_cues")
    chunks = []
    size = 0
    for cue in cues:
        if (cue.cue_id > 999999999
                or any(ord(ch) < 32 and ch not in "\n\t" or ord(ch) == 127
                       for ch in cue.text)
                or any(not line.strip() for line in cue.text.split("\n"))):
            raise CandidateRejected("caption_srt_content")
        data = (f"{cue.cue_id}\n{_srt_stamp(cue.start_ms)} --> "
                f"{_srt_stamp(cue.end_ms)}\n{cue.text}\n").encode("utf-8")
        size += len(data) + bool(chunks)
        if size > MAX_SRT:
            raise CandidateRejected("caption_srt_size")
        chunks.append(data)
    return b"\n".join(chunks)


@contextmanager
def stage_strict_srt(parent, budget, candidate, original, result, *, validate_final):
    """Qualification-only private staging of a complete Arabic SRT.

    Trusted caller supplies independently admitted candidate, original complete
    validated cues and actual strict translation result. The final validator
    must independently verify source completeness, identity, language,
    semantic/format preservation and timing against original evidence.
    The existing SRT validator must return identical bytes (no repairs).
    The private workspace owns the file, enforces byte/deadline accounting
    and cleans it on exit. No public destination, cache or delivery occurs.
    Only use the returned path within this context; no atomic publication
    to a shared destination is implied.
    """
    from media_budget import JobBudget, Resource
    from media_workspace import owned_workspace
    from providers import ProviderError
    from subtitle_download import validate_srt

    if (type(budget) is not JobBudget or not isinstance(candidate, CaptionCandidate)
            or candidate.policy != STRICT_POLICY or type(result) is not StrictBatchResult
            or not callable(validate_final) or not _document_valid(original)
            or not _document_valid(result.cues)
            or _cue_mapping(original) != _cue_mapping(result.cues)
            or type(result.route) is not tuple
            or any(not isinstance(leg, RouteLeg)
                   or not re.fullmatch(r"(?:opus|argos):[0-9a-f]{64}", leg.engine_reference)
                   for leg in result.route)):
        raise CandidateRejected("caption_srt_evidence")
    if candidate.language.group == "ar" and result.cues != original:
        raise CandidateRejected("caption_srt_identity")
    budget.remaining_seconds()
    data = _strict_srt_bytes(result.cues)
    language = result.route[-1].target if result.route else candidate.language
    try:
        artifact = ValidatedArtifact(candidate, hashlib.sha256(data).hexdigest(),
                                     len(result.cues), language, result.route,
                                     SourceStatus.COMPLETE)
    except ValueError:
        raise CandidateRejected("caption_srt_evidence") from None
    if not strict_artifact_ready(artifact):
        raise CandidateRejected("caption_srt_evidence")
    budget.charge({Resource.ATTEMPTS: 1, Resource.PARSER_UNITS: len(data)})
    try:
        checked = validate_srt(data, language.code)
    except ProviderError:
        raise CandidateRejected("caption_srt_validation") from None
    if checked != data:
        raise CandidateRejected("caption_srt_changed")
    # Do not catch budget/cancellation or internal validator defects as
    # recoverable candidate failures. False is an explicit rejection.
    if validate_final(candidate, original, result, data) is not True:
        raise CandidateRejected("caption_srt_validation")
    budget.remaining_seconds()
    with owned_workspace(parent, budget) as workspace:
        path = workspace.write("caption.srt", data)
        yield StagedCaption(artifact, path)
