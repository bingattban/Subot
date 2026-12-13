"""Immutable job-local evidence for future strict caption orchestration.

Construction validates shape, not authorization, identity or model capability.
Only diagnostic_fields() is approved for diagnostic serialization; never
serialize the whole object. No acquisition URLs, credentials or cue text.
"""
from dataclasses import dataclass, field
from enum import Enum
import math
import re

from language_policy import LanguageEvidence, STRICT_POLICY, LEGACY_POLICY, STRICT_PRIORITY


class RequestPath(str, Enum):
    VIDEO = "video"
    MOVIE = "movie"


class SourceStatus(str, Enum):
    COMPLETE = "complete"
    PARTIAL = "partial"
    UNAVAILABLE = "unavailable"
    REJECTED = "rejected"


class EvidenceStatus(str, Enum):
    VERIFIED = "verified"
    UNKNOWN = "unknown"
    CONFLICT = "conflict"
    NOT_APPLICABLE = "not_applicable"


class CandidateKind(str, Enum):
    HUMAN = "human"
    AUTOMATIC = "automatic"
    UNKNOWN = "unknown"


class CaptionFormat(str, Enum):
    SRT = "srt"
    VTT = "vtt"
    ASS = "ass"
    SSA = "ssa"
    TTML = "ttml"
    OTHER = "other"


def _enum(value, cls):
    if not isinstance(value, cls):
        raise ValueError("Invalid evidence enum")


def _bounded_text(value, limit, optional=False):
    if (not isinstance(value, str) or len(value) > limit
            or (not optional and not value.strip())
            or any(ord(c) < 32 or ord(c) == 127 for c in value)):
        raise ValueError("Invalid internal reference")


def _language(value):
    if not isinstance(value, LanguageEvidence):
        raise ValueError("Invalid language evidence")
    _bounded_text(value.raw_tag, 120)
    if (not isinstance(value.code, str) or not re.fullmatch(r"[a-z]{2,3}", value.code)
            or value.code in {"und", "mul", "zxx", "mis"}
            or value.group not in STRICT_PRIORITY):
        raise ValueError("Invalid language evidence")
    if (not isinstance(value.script, str) or not re.fullmatch(r"(?:[A-Z][a-z]{3})?", value.script)
            or not isinstance(value.region, str) or not re.fullmatch(r"(?:[A-Z]{2}|[0-9]{3})?", value.region)):
        raise ValueError("Invalid language metadata")
    expected = ("fil" if value.code in ("fil", "tl", "tgl") else
                "zh" if value.code in ("zh", "cmn", "yue") else
                value.code if value.code in STRICT_PRIORITY[:-1] else "OTHER")
    if value.group != expected:
        raise ValueError("Inconsistent language rank")


def _policy(value):
    if value not in (LEGACY_POLICY, STRICT_POLICY):
        raise ValueError("Invalid policy version")


@dataclass(frozen=True)
class MediaIdentity:
    path: RequestPath
    # Opaque job-local reference to already verified identity evidence.
    reference: str = field(repr=False)
    status: EvidenceStatus

    def __post_init__(self):
        _enum(self.path, RequestPath)
        _bounded_text(self.reference, 512)
        _enum(self.status, EvidenceStatus)
        if self.status is not EvidenceStatus.VERIFIED:
            raise ValueError("Verified identity evidence required")


@dataclass(frozen=True)
class DurationEvidence:
    status: EvidenceStatus
    seconds: float | None = None

    def __post_init__(self):
        _enum(self.status, EvidenceStatus)
        if self.status is EvidenceStatus.VERIFIED:
            if (type(self.seconds) not in (int, float)
                    or not 0 < self.seconds <= 10**10
                    or not math.isfinite(self.seconds)):
                raise ValueError("Invalid verified duration")
        elif self.seconds is not None:
            raise ValueError("Unverified duration cannot carry seconds")
        # This is evidence only; existing five-hour/long-video gates remain.


@dataclass(frozen=True)
class CaptionCandidate:
    identity: MediaIdentity
    source_id: str = field(repr=False)
    track_id: str = field(repr=False)
    language: LanguageEvidence
    kind: CandidateKind
    format: CaptionFormat
    release_status: EvidenceStatus
    duration: DurationEvidence
    source_status: SourceStatus
    release_reference: str = field(default="", repr=False)
    policy: str = STRICT_POLICY

    def __post_init__(self):
        if not isinstance(self.identity, MediaIdentity) or not isinstance(self.duration, DurationEvidence):
            raise ValueError("Invalid media evidence")
        _bounded_text(self.source_id, 120)
        _bounded_text(self.track_id, 512)
        _bounded_text(self.release_reference, 512, optional=True)
        _language(self.language)
        _enum(self.kind, CandidateKind)
        _enum(self.format, CaptionFormat)
        _enum(self.release_status, EvidenceStatus)
        _enum(self.source_status, SourceStatus)
        _policy(self.policy)

    def diagnostic_fields(self):
        # Explicit allowlist; do not expose source/track/identity references,
        # raw language tags, release strings, exact duration or identifiers.
        return {"path": self.identity.path.value, "group": self.language.group,
                "kind": self.kind.value, "format": self.format.value,
                "release": self.release_status.value, "duration": self.duration.status.value,
                "source_status": self.source_status.value, "policy": self.policy}


@dataclass(frozen=True)
class RouteLeg:
    source: LanguageEvidence
    target: LanguageEvidence
    engine_reference: str = field(repr=False)

    def __post_init__(self):
        _language(self.source)
        _language(self.target)
        _bounded_text(self.engine_reference, 120)
        # No engine support or licensing is implied by this descriptor.


@dataclass(frozen=True)
class ValidatedArtifact:
    candidate: CaptionCandidate
    sha256: str = field(repr=False)
    cue_count: int
    language: LanguageEvidence
    route: tuple[RouteLeg, ...]
    completeness: SourceStatus

    def __post_init__(self):
        if not isinstance(self.candidate, CaptionCandidate):
            raise ValueError("Invalid candidate")
        if not isinstance(self.sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", self.sha256):
            raise ValueError("Invalid artifact digest")
        if type(self.cue_count) is not int or not 0 < self.cue_count <= 10_000_000:
            raise ValueError("Invalid cue count")
        _language(self.language)
        _enum(self.completeness, SourceStatus)
        if self.completeness not in (SourceStatus.COMPLETE, SourceStatus.PARTIAL):
            raise ValueError("Invalid artifact completeness")
        if (type(self.route) is not tuple or len(self.route) > 2
                or any(not isinstance(leg, RouteLeg) for leg in self.route)):
            raise ValueError("Invalid route descriptor")
        # Provenance must be continuous; exact engine identifiers and route
        # qualification are a separate capability gate.
        def code_key(lang):
            return lang.code, lang.script, lang.region
        if self.route:
            if (code_key(self.route[0].source) != code_key(self.candidate.language)
                    or code_key(self.route[-1].target) != code_key(self.language)
                    or any(code_key(a.target) != code_key(b.source)
                           for a, b in zip(self.route, self.route[1:]))):
                raise ValueError("Discontinuous route provenance")
        elif code_key(self.candidate.language) != code_key(self.language):
            raise ValueError("Missing route provenance")

    def diagnostic_fields(self):
        return {**self.candidate.diagnostic_fields(), "output_group": self.language.group,
                "cue_count": self.cue_count, "legs": len(self.route),
                "artifact_completeness": self.completeness.value}


@dataclass(frozen=True)
class RankingEvidence:
    """Caller-admitted candidate plus qualified tie-break evidence.

    Not an access, identity, edition or timing verifier. Unknown provenance
    is conservative, below known automatic; never infer human authorship.
    """
    candidate: CaptionCandidate
    source_order: int
    timing_status: EvidenceStatus
    hearing_impaired: bool
    downloads: int

    def __post_init__(self):
        if not isinstance(self.candidate, CaptionCandidate):
            raise ValueError("Invalid candidate")
        if self.candidate.policy != STRICT_POLICY:
            raise ValueError("Strict ranking requires strict policy")
        _enum(self.timing_status, EvidenceStatus)
        if (type(self.source_order) is not int or not 0 <= self.source_order <= 10000
                or type(self.downloads) is not int or not 0 <= self.downloads <= 10**10
                or type(self.hearing_impaired) is not bool):
            raise ValueError("Invalid ranking evidence")
        if (self.candidate.source_status not in (SourceStatus.COMPLETE, SourceStatus.PARTIAL)
                or self.candidate.release_status is EvidenceStatus.CONFLICT
                or self.timing_status is EvidenceStatus.CONFLICT
                or self.candidate.duration.status is EvidenceStatus.CONFLICT):
            raise ValueError("Conflicting or unavailable candidate")


def rank_admitted_candidates(rows):
    """Deterministic rank of already admitted candidates; no live selection.

    Language outranks all tie-breaks. Completeness is preserved separately.
    No deduplication or attempt scheduling: distinct releases/tracks must
    survive to the later inventory and bounded provider-fairness stage.
    """
    if type(rows) is not tuple or any(not isinstance(row, RankingEvidence) for row in rows):
        raise ValueError("Invalid ranking inventory")
    if rows and any(row.candidate.identity != rows[0].candidate.identity for row in rows):
        raise ValueError("Mixed request identity")
    kind_order = {CandidateKind.HUMAN: 0, CandidateKind.AUTOMATIC: 1, CandidateKind.UNKNOWN: 2}
    def key(row):
        c = row.candidate
        return (c.language.rank, kind_order[c.kind],
                c.release_status is not EvidenceStatus.VERIFIED,
                row.timing_status is not EvidenceStatus.VERIFIED,
                row.hearing_impaired, -row.downloads, row.source_order,
                c.language.code, c.source_id, c.track_id, c.release_reference,
                c.language.raw_tag, c.language.script, c.language.region,
                c.format.value, c.source_status.value, c.release_status.value,
                row.timing_status.value, c.duration.status.value,
                c.duration.seconds or 0)
    return tuple(sorted(rows, key=key))
