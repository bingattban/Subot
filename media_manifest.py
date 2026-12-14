"""Qualification-only bounded HLS reference inspection; no I/O.

This deliberately narrow subset is not a general HLS parser/player.
It admits only complete, plain same-origin HTTPS media playlists.
Every returned target still requires fresh DNS, peer and TLS qualification
before use. No production adapter invokes this module.
"""
from enum import Enum
import re

from media_budget import JobBudget, Resource
from media_security import NetworkPolicy

MAX_MANIFEST_BYTES = 65536
MAX_SEGMENTS = 64
MAX_LINE_BYTES = 4096
MAX_LINES = 2 * MAX_SEGMENTS + 5
_DURATION = re.compile(r"#EXTINF:[0-9]{1,6}(?:\.[0-9]{1,6})?,")
_VERSION = re.compile(r"#EXT-X-VERSION:[1-9]")
_TARGET = re.compile(r"#EXT-X-TARGETDURATION:[1-9][0-9]{0,5}")
_SEQUENCE = re.compile(r"#EXT-X-MEDIA-SEQUENCE:[0-9]{1,10}")


class ManifestReason(str, Enum):
    INVALID = "invalid_manifest"
    SIZE = "manifest_size"
    FORMAT = "manifest_format"
    REFERENCES = "manifest_references"
    ORIGIN = "manifest_origin"


class ManifestFailure(ValueError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason.value)


def _require(condition, reason=ManifestReason.FORMAT):
    if not condition:
        raise ManifestFailure(reason)


def qualify_manifest_references(policy, parent, body, *, budget):
    """Inspect only bounded plain HLS references, atomically or fail closed.

    Raises ManifestFailure for syntax/size/origin, SecurityFailure for
    network admission, BudgetFailure for resource/deadline/cancellation.
    No manifest fetching, nested expansion, key loading or media decoding.
    The result is not evidence of playable HLS or authorized content.
    """
    _require(type(policy) is NetworkPolicy and type(budget) is JobBudget
             and type(body) is bytes, ManifestReason.INVALID)
    _require(0 < len(body) <= MAX_MANIFEST_BYTES, ManifestReason.SIZE)
    policy._checked(parent)
    _require(parent.scheme == "https", ManifestReason.ORIGIN)
    with budget.slot():
        budget.charge({Resource.ATTEMPTS: 1, Resource.PARSER_UNITS: len(body)})
        try:
            text = body.decode("ascii")
        except UnicodeError:
            raise ManifestFailure(ManifestReason.FORMAT) from None
        # Accept LF or CRLF only; reject mixed controls and blank lines.
        text = text.replace("\r\n", "\n")
        _require(all(c == "\n" or 32 <= ord(c) <= 126 for c in text))
        lines = text.removesuffix("\n").split("\n")
        _require(len(lines) <= MAX_LINES, ManifestReason.SIZE)
        _require(all(0 < len(line) <= MAX_LINE_BYTES for line in lines),
                 ManifestReason.SIZE)
        _require(lines[0] == "#EXTM3U" and lines[-1] == "#EXT-X-ENDLIST")
        seen = set()
        pending = False
        targets = []
        for line in lines[1:-1]:
            budget.remaining_seconds()
            if pending:
                _require(not line.startswith("#"))
                _require(len(targets) < MAX_SEGMENTS, ManifestReason.REFERENCES)
                child = policy.nested(parent, line)
                _require(child.origin == parent.origin, ManifestReason.ORIGIN)
                targets.append(child)
                pending = False
            elif _DURATION.fullmatch(line):
                pending = True
            else:
                # Reject variant playlists, keys, maps, byte ranges, unknown
                # tags and any unexpected URI rather than silently ignoring.
                _require(not targets and any(pattern.fullmatch(line)
                         for pattern in (_VERSION, _TARGET, _SEQUENCE)))
                tag = line.partition(":")[0]
                _require(tag not in seen)
                seen.add(tag)
        _require(not pending and bool(targets))
        _require("#EXT-X-TARGETDURATION" in seen)
        budget.remaining_seconds()
        return tuple(targets)
