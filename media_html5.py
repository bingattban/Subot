"""Inactive, bounded HTML5 declaration inspection. No I/O or execution.

This deliberately conservative fragment subset accepts one explicit video
with one declared media reference and directly associated caption tracks.
It does not prove identity, duration, language correctness, access rights
or absence of DRM. Results are partial evidence, never download permits.
"""
from dataclasses import dataclass, field
from enum import Enum
from html.parser import HTMLParser
import re

from media_budget import JobBudget, Resource
from media_contracts import SourceStatus
from media_security import NetworkPolicy, Target

MAX_HTML_BYTES = 65536
MAX_EVENTS = 256
MAX_TRACKS = 16
MAX_ATTRIBUTES = 8
MAX_DEPTH = 16
_ID = re.compile(r"[A-Za-z0-9_-]{1,80}")
_LANG = re.compile(r"[A-Za-z]{2,3}(?:-[A-Za-z]{4})?(?:-(?:[A-Za-z]{2}|[0-9]{3}))?(?:-(?:[A-Za-z0-9]{5,8}|[0-9][A-Za-z0-9]{3}))*")
_WRAPPERS = frozenset(("html", "body", "div", "section"))


class HtmlReason(str, Enum):
    INVALID = "html_invalid"
    SIZE = "html_size"
    STRUCTURE = "html_structure"
    AMBIGUOUS = "html_ambiguous"
    ORIGIN = "html_origin"
    TRACK = "html_track"


class HtmlFailure(ValueError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason.value)


def _require(condition, reason=HtmlReason.STRUCTURE):
    if not condition:
        raise HtmlFailure(reason)


@dataclass(frozen=True)
class DeclaredTrack:
    source_id: str = field(repr=False)
    target: Target = field(repr=False)
    language_tag: str = field(repr=False)
    kind: str
    track_id: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class DeclaredVideo:
    source_id: str = field(repr=False)
    target: Target = field(repr=False)
    tracks: tuple[DeclaredTrack, ...] = field(repr=False)
    status: SourceStatus = SourceStatus.PARTIAL

    def diagnostic_fields(self):
        return {"adapter": "html5_declarations", "status": self.status.value,
                "track_count": len(self.tracks)}


class _Declarations(HTMLParser):
    def __init__(self, policy, parent, budget):
        super().__init__(convert_charrefs=True)
        self.policy, self.parent, self.budget = policy, parent, budget
        self.events = 0
        self.stack = []
        self.source_id = None
        self.media = None
        self.tracks = []
        self.track_ids = set()
        self.seen_refs = set()

    def _event(self):
        self.budget.remaining_seconds()
        self.events += 1
        _require(self.events <= MAX_EVENTS, HtmlReason.SIZE)

    def _reference(self, value):
        child = self.policy.nested(self.parent, value)
        _require(child.origin == self.parent.origin, HtmlReason.ORIGIN)
        _require(child.url not in self.seen_refs, HtmlReason.AMBIGUOUS)
        self.seen_refs.add(child.url)
        return child

    def handle_starttag(self, tag, attrs):
        self._event()
        _require(len(attrs) <= MAX_ATTRIBUTES, HtmlReason.SIZE)
        values = dict(attrs)
        _require(len(values) == len(attrs))
        inside = bool(self.stack and self.stack[-1] == "video")
        if tag in _WRAPPERS:
            _require(not inside and not values)
        elif tag == "video":
            _require(not inside and self.source_id is None, HtmlReason.AMBIGUOUS)
            _require(not set(values) - {"id", "src", "controls"})
            source_id = values.get("id")
            _require(isinstance(source_id, str) and _ID.fullmatch(source_id))
            self.source_id = source_id
            if "src" in values:
                self.media = self._reference(values["src"])
        elif tag == "source":
            _require(inside and self.media is None, HtmlReason.AMBIGUOUS)
            _require(not set(values) - {"src", "type"} and "src" in values)
            if "type" in values:
                _require(values["type"] in ("video/mp4", "video/webm", "video/ogg"))
            self.media = self._reference(values["src"])
            return
        elif tag == "track":
            _require(inside and len(self.tracks) < MAX_TRACKS, HtmlReason.TRACK)
            _require(not set(values) - {"id", "src", "kind", "srclang", "label", "default"},
                     HtmlReason.TRACK)
            kind, language = values.get("kind"), values.get("srclang")
            _require(kind in ("subtitles", "captions") and isinstance(language, str)
                     and len(language) <= 120 and _LANG.fullmatch(language)
                     and language.split("-")[0].lower() not in {"und", "mul", "zxx", "mis"}
                     and "src" in values, HtmlReason.TRACK)
            track_id = values.get("id")
            if "id" in values:
                _require(isinstance(track_id, str) and _ID.fullmatch(track_id)
                         and track_id != self.source_id and track_id not in self.track_ids,
                         HtmlReason.TRACK)
                self.track_ids.add(track_id)
            self.tracks.append(DeclaredTrack(self.source_id, self._reference(values["src"]),
                                             language, kind, track_id))
            return
        else:
            # No scripts, base rewriting, templates, frames, foreign content,
            # hidden metadata, or unsupported media/DRM declarations.
            raise HtmlFailure(HtmlReason.STRUCTURE)
        _require(len(self.stack) < MAX_DEPTH, HtmlReason.SIZE)
        self.stack.append(tag)

    def handle_startendtag(self, tag, attrs):
        _require(tag in ("source", "track"))
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        self._event()
        _require(bool(self.stack) and self.stack[-1] == tag)
        self.stack.pop()

    def handle_data(self, data):
        self._event()
        _require("<" not in data and ">" not in data)
        _require("video" not in self.stack or not data.strip())

    def handle_comment(self, data):
        self._event()

    def handle_decl(self, decl):
        self._event()
        _require(decl.lower() == "doctype html" and not self.stack and self.source_id is None)

    def handle_pi(self, data):
        raise HtmlFailure(HtmlReason.STRUCTURE)

    def unknown_decl(self, data):
        raise HtmlFailure(HtmlReason.STRUCTURE)

    def result(self):
        _require(not self.stack and self.source_id is not None and self.media is not None)
        return DeclaredVideo(self.source_id, self.media, tuple(self.tracks))


def inspect_html5_declarations(policy, parent, body, *, budget):
    """Offline strict subset only; reject rather than guess association.

    Callers supply already-authorized bytes; no fetching, script evaluation,
    DNS, duration probing or content validation here. Every reference is
    admitted under the same-origin HTTPS policy and must be requalified
    before any later request. HTMLParser is not a browser DOM validator.
    """
    _require(type(policy) is NetworkPolicy and type(parent) is Target
             and type(body) is bytes and type(budget) is JobBudget, HtmlReason.INVALID)
    _require(0 < len(body) <= MAX_HTML_BYTES, HtmlReason.SIZE)
    policy._checked(parent)
    _require(parent.scheme == "https", HtmlReason.ORIGIN)
    with budget.slot():
        budget.charge({Resource.ATTEMPTS: 1, Resource.PARSER_UNITS: len(body)})
        try:
            text = body.decode("utf-8")
        except UnicodeError:
            raise HtmlFailure(HtmlReason.INVALID) from None
        _require(all(c in "\t\r\n" or (ord(c) >= 32 and not 127 <= ord(c) <= 159)
                     for c in text), HtmlReason.INVALID)
        parser = _Declarations(policy, parent, budget)
        parser.feed(text)
        # HTMLParser.close() is a tolerant EOF recovery operation, not a
        # validity check. Some interpreter versions silently discard an
        # incomplete token instead of emitting a handle_data callback.
        # Check the CPython parser's pending-input buffer before recovery;
        # an unknown implementation without this buffer fails closed.
        pending = getattr(parser, "rawdata", None)
        _require(type(pending) is str and not pending.strip())
        parser.close()
        _require(getattr(parser, "rawdata", None) == "")
        budget.remaining_seconds()
        return parser.result()
