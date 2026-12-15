"""Inactive primary-first discovery facade; no download or delivery permit.

Trusted callers bind a normalized URL to the current existing job. The
legacy loader retains its cache, identity, duration and direct-probe rules.
No additive adapter is dispatched until its separate qualification passes.
"""
from dataclasses import dataclass, field
from enum import Enum
import re

from media_qualification import QualificationFailure, require_qualified_adapter
from runtime_safety import metadata_failure_detail, public_url_syntax
from video_duration import VideoDurationError, require_video_info
from video_selection import Candidate, candidate_from_info


class DiscoveryStatus(str, Enum):
    PRIMARY = "primary"
    EMPTY = "recoverable_empty"
    REFUSED = "source_refused"
    UNSUPPORTED = "unsupported"
    BLOCKED = "blocked"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass(frozen=True)
class DiscoveryRequest:
    job_id: str = field(repr=False)
    url: str = field(repr=False)
    expected_identity: str | None = field(default=None, repr=False)

    def __post_init__(self):
        if (type(self.job_id) is not str or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", self.job_id)
                or type(self.url) is not str or not 1 <= len(self.url) <= 8192
                or not public_url_syntax(self.url)
                or (self.expected_identity is not None
                    and (type(self.expected_identity) is not str
                         or not re.fullmatch(r"[a-f0-9]{64}", self.expected_identity)))):
            raise ValueError("invalid_discovery_request")


@dataclass(frozen=True)
class DiscoveryResult:
    request: DiscoveryRequest = field(repr=False)
    status: DiscoveryStatus
    candidate: Candidate | None = field(default=None, repr=False)

    def __post_init__(self):
        if (type(self.request) is not DiscoveryRequest or type(self.status) is not DiscoveryStatus
                or (self.status is DiscoveryStatus.PRIMARY and type(self.candidate) is not Candidate)
                or (self.status is not DiscoveryStatus.PRIMARY and self.candidate is not None)):
            raise ValueError("invalid_discovery_result")

    def diagnostic_fields(self):
        return {"status": self.status.value, "source": "primary"}


def resolve_primary(request, *, current_job_id, load_metadata, cancelled=lambda: False):
    """Call a trusted existing loader once; None means explicit empty result.

    The loader must map only the existing NoVideoMetadata exception to None.
    Unknown exceptions, ambiguous metadata and policy errors are terminal.
    This does not interrupt blocking legacy I/O or qualify its network egress.
    """
    if (type(request) is not DiscoveryRequest or type(current_job_id) is not str
            or request.job_id != current_job_id
            or not callable(load_metadata) or not callable(cancelled)):
        raise ValueError("invalid_discovery_context")

    def result(status, candidate=None):
        return DiscoveryResult(request, status, candidate)

    if cancelled():
        return result(DiscoveryStatus.CANCELLED)
    try:
        info = load_metadata(request.url, request.expected_identity)
    except VideoDurationError:
        return result(DiscoveryStatus.BLOCKED)
    except Exception as error:
        detail = metadata_failure_detail(error)
        if detail in {"metadata_access_denied HTTP 401", "metadata_access_denied HTTP 403",
                      "metadata_http HTTP 402", "metadata_http HTTP 407",
                      "metadata_rate_limited HTTP 429", "metadata_http HTTP 451"}:
            return result(DiscoveryStatus.REFUSED)
        if detail == "metadata_unsupported_extractor":
            return result(DiscoveryStatus.UNSUPPORTED)
        return result(DiscoveryStatus.FAILED)
    if cancelled():
        return result(DiscoveryStatus.CANCELLED)
    if info is None:
        return result(DiscoveryStatus.EMPTY if request.expected_identity is None
                      else DiscoveryStatus.BLOCKED)
    if type(info) is not dict or not info:
        return result(DiscoveryStatus.FAILED)
    try:
        require_video_info(info)
        candidate = candidate_from_info(info, request.url)
    except VideoDurationError:
        return result(DiscoveryStatus.BLOCKED)
    if (candidate is None or (request.expected_identity is not None
                              and candidate.identity != request.expected_identity)):
        return result(DiscoveryStatus.BLOCKED)
    return result(DiscoveryStatus.PRIMARY, candidate)


def require_additive_dispatch(result, adapter, *, current_request, current_job_id,
                              cancelled=lambda: False):
    """Only matching, active, explicitly empty requests reach qualification.

    Trusted caller supplies the current request/job and cancellation state.
    Matching context is necessary, not proof of fresh evidence or authority.
    This function grants no download/ASR permission and executes no adapter.
    All current candidates remain unqualified by the source-reviewed gate.
    """
    if (type(result) is not DiscoveryResult
            or type(current_request) is not DiscoveryRequest
            or type(current_job_id) is not str
            or current_request.job_id != current_job_id
            or result.request != current_request
            or result.status is not DiscoveryStatus.EMPTY
            or current_request.expected_identity is not None
            or not callable(cancelled) or cancelled()):
        raise QualificationFailure()
    require_qualified_adapter(adapter)
