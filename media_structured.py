"""Offline inspection of a strict Schema.org VideoObject JSON-LD subset.

No JSON-LD expansion, context retrieval, script extraction, or network I/O.
Declared identifiers, MIME types and languages are not verified evidence.
"""
from dataclasses import dataclass, field
from enum import Enum
import json
import re

from media_budget import JobBudget, Resource
from media_contracts import SourceStatus
from media_security import NetworkPolicy, Target

MAX_JSON_BYTES = 65536
MAX_JSON_DEPTH = 8
MAX_CAPTIONS = 16
_ID = re.compile(r"[A-Za-z0-9_-]{1,80}")
_LANG = re.compile(r"[A-Za-z]{2,3}(?:-[A-Za-z]{4})?(?:-(?:[A-Za-z]{2}|[0-9]{3}))?(?:-(?:[A-Za-z0-9]{5,8}|[0-9][A-Za-z0-9]{3}))*")
_DURATION = re.compile(r"PT(?=[0-9])(?:[0-9]{1,6}H)?(?:[0-9]{1,6}M)?(?:[0-9]{1,6}(?:\.[0-9]{1,6})?S)?")
_VIDEO_KEYS = frozenset(("@context", "@type", "identifier", "contentUrl",
                         "encodingFormat", "caption", "duration"))
_CAPTION_KEYS = frozenset(("@type", "identifier", "contentUrl", "inLanguage", "encodingFormat"))
_CAPTION_TYPES = frozenset(("text/vtt", "application/x-subrip", "application/ttml+xml"))


class StructuredReason(str, Enum):
    INVALID = "structured_invalid"
    SIZE = "structured_size"
    SHAPE = "structured_shape"
    AMBIGUOUS = "structured_ambiguous"
    ORIGIN = "structured_origin"


class StructuredFailure(ValueError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason.value)


def _require(ok, reason=StructuredReason.SHAPE):
    if not ok:
        raise StructuredFailure(reason)


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        _require(key not in result, StructuredReason.AMBIGUOUS)
        result[key] = value
    return result


def _reject_number(_):
    # This subset does not require JSON numbers. Avoid arbitrary numeric work
    # and reject nonstandard Infinity/NaN rather than interpreting them.
    raise StructuredFailure(StructuredReason.SHAPE)


def _bound_depth(text, budget):
    """Bound nesting before the decoder allocates nested objects."""
    depth = 0
    quoted = escaped = False
    for i, char in enumerate(text):
        if i % 1024 == 0:
            budget.remaining_seconds()
        if quoted:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char in "[{":
            depth += 1
            _require(depth <= MAX_JSON_DEPTH, StructuredReason.SIZE)
        elif char in "]}":
            depth -= 1
            _require(depth >= 0)
    _require(not quoted and depth == 0)


@dataclass(frozen=True)
class StructuredCaption:
    source_id: str = field(repr=False)
    track_id: str = field(repr=False)
    target: Target = field(repr=False)
    language_tag: str = field(repr=False)
    declared_format: str


@dataclass(frozen=True)
class StructuredVideo:
    source_id: str = field(repr=False)
    target: Target = field(repr=False)
    captions: tuple[StructuredCaption, ...] = field(repr=False)
    status: SourceStatus = SourceStatus.PARTIAL

    def diagnostic_fields(self):
        return {"adapter": "structured_declarations", "status": self.status.value,
                "track_count": len(self.captions)}


def _identifier(value):
    _require(type(value) is str and _ID.fullmatch(value))
    return value


def inspect_structured_declarations(policy, parent, body, *, budget):
    """Inspect one authorized, supplied VideoObject, not a general JSON-LD graph.

    Context is a literal identifier, never dereferenced. Duration is optional
    syntax only and never returned as verified evidence. All declared URLs
    still need authorization, fresh DNS/peer/TLS and content qualification.
    """
    _require(type(policy) is NetworkPolicy and type(parent) is Target
             and type(body) is bytes and type(budget) is JobBudget, StructuredReason.INVALID)
    _require(0 < len(body) <= MAX_JSON_BYTES, StructuredReason.SIZE)
    policy._checked(parent)
    _require(parent.scheme == "https", StructuredReason.ORIGIN)
    with budget.slot():
        budget.charge({Resource.ATTEMPTS: 1, Resource.PARSER_UNITS: len(body)})
        try:
            text = body.decode("utf-8")
            _bound_depth(text, budget)
            obj = json.loads(text, object_pairs_hook=_unique_object,
                             parse_int=_reject_number, parse_float=_reject_number,
                             parse_constant=_reject_number)
        except (UnicodeError, json.JSONDecodeError, RecursionError):
            raise StructuredFailure(StructuredReason.INVALID) from None
        _require(type(obj) is dict and not set(obj) - _VIDEO_KEYS
                 and obj.get("@context") in ("https://schema.org", "https://schema.org/")
                 and obj.get("@type") == "VideoObject")
        source = _identifier(obj.get("identifier"))
        if "duration" in obj:
            duration = obj["duration"]
            _require(type(duration) is str and len(duration) <= 40 and _DURATION.fullmatch(duration))
        if "encodingFormat" in obj:
            _require(obj["encodingFormat"] in ("video/mp4", "video/webm", "video/ogg"))
        seen = set()

        def reference(value):
            _require(type(value) is str)
            target = policy.nested(parent, value)
            _require(target.origin == parent.origin, StructuredReason.ORIGIN)
            _require(target.url not in seen, StructuredReason.AMBIGUOUS)
            seen.add(target.url)
            return target

        media = reference(obj.get("contentUrl"))
        captions = obj.get("caption", [])
        if type(captions) is dict:
            captions = [captions]
        _require(type(captions) is list)
        _require(len(captions) <= MAX_CAPTIONS, StructuredReason.SIZE)
        result, ids = [], {source}
        for track in captions:
            budget.remaining_seconds()
            _require(type(track) is dict and not set(track) - _CAPTION_KEYS
                     and track.get("@type") == "MediaObject")
            track_id = _identifier(track.get("identifier"))
            _require(track_id not in ids, StructuredReason.AMBIGUOUS)
            ids.add(track_id)
            lang = track.get("inLanguage")
            _require(type(lang) is str and len(lang) <= 120 and _LANG.fullmatch(lang)
                     and lang.split("-")[0].lower() not in ("und", "mul", "zxx", "mis"))
            fmt = track.get("encodingFormat")
            _require(type(fmt) is str and fmt in _CAPTION_TYPES)
            result.append(StructuredCaption(source, track_id, reference(track.get("contentUrl")), lang, fmt))
        budget.remaining_seconds()
        return StructuredVideo(source, media, tuple(result))
