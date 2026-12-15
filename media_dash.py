"""Offline strict DASH MPD sidecar declaration subset; no network or playback."""
from dataclasses import dataclass, field
import re
from xml.etree import ElementTree as ET

from media_budget import JobBudget, Resource
from media_contracts import SourceStatus
from media_manifest import MAX_MANIFEST_BYTES, MAX_LINE_BYTES, ManifestFailure, ManifestReason
from media_security import NetworkPolicy, Target

NS = "{urn:mpeg:dash:schema:mpd:2011}"
MAX_TRACKS = 16
MAX_DEPTH = 5
MAX_NODES = 2 + 3 * (MAX_TRACKS + 1)
_ID = re.compile(r"[A-Za-z0-9_-]{1,80}")
_LANG = re.compile(r"[A-Za-z]{2,3}(?:-[A-Za-z]{4})?(?:-(?:[A-Za-z]{2}|[0-9]{3}))?(?:-(?:[A-Za-z0-9]{5,8}|[0-9][A-Za-z0-9]{3}))*")
_TIME = re.compile(r"PT(?=[0-9])(?:[0-9]{1,6}H)?(?:[0-9]{1,6}M)?(?:[0-9]{1,6}(?:\.[0-9]{1,6})?S)?")
_TEXT_TYPES = ("text/vtt", "application/ttml+xml")


def _require(ok, reason=ManifestReason.FORMAT):
    if not ok:
        raise ManifestFailure(reason)


class _BoundedTree(ET.TreeBuilder):
    def __init__(self, budget):
        super().__init__()
        self.budget = budget
        self.depth = self.nodes = 0

    def start(self, tag, attrs):
        self.budget.remaining_seconds()
        self.depth += 1
        self.nodes += 1
        _require(self.depth <= MAX_DEPTH and self.nodes <= MAX_NODES, ManifestReason.SIZE)
        _require(len(attrs) <= 8, ManifestReason.SIZE)
        return super().start(tag, attrs)

    def end(self, tag):
        self.depth -= 1
        return super().end(tag)


def _node(node, name, keys, *, leaf=False):
    _require(node.tag == NS + name and not set(node.attrib) - set(keys))
    _require(not (node.tail or "").strip())
    if not leaf:
        _require(not (node.text or "").strip())


def _id(value):
    _require(type(value) is str and _ID.fullmatch(value))
    return value


def _time_attrs(node, keys):
    for key in keys:
        if key in node.attrib:
            value = node.attrib[key]
            _require(len(value) <= 40 and _TIME.fullmatch(value))


@dataclass(frozen=True)
class DashTrack:
    period_id: str = field(repr=False)
    adaptation_id: str = field(repr=False)
    representation_id: str = field(repr=False)
    target: Target = field(repr=False)
    language_tag: str = field(repr=False)
    declared_format: str


@dataclass(frozen=True)
class DashDeclarations:
    manifest: Target = field(repr=False)
    period_id: str = field(repr=False)
    video_id: str = field(repr=False)
    video_representation_id: str = field(repr=False)
    video: Target = field(repr=False)
    subtitles: tuple[DashTrack, ...] = field(repr=False)
    status: SourceStatus = SourceStatus.PARTIAL

    def diagnostic_fields(self):
        return {"adapter": "dash_subtitle_declarations", "status": self.status.value,
                "track_count": len(self.subtitles)}


def inspect_dash_subtitle_declarations(policy, parent, body, *, budget):
    """One static Period, one video representation, explicit sidecar tracks.

    Only supplied authorized bytes; no XML entities, DTD, external references
    outside the admitted origin, segment expansion, XLink or ContentProtection.
    No verified duration, identity, DRM absence or download permission.
    """
    _require(type(policy) is NetworkPolicy and type(parent) is Target
             and type(body) is bytes and type(budget) is JobBudget, ManifestReason.INVALID)
    _require(0 < len(body) <= MAX_MANIFEST_BYTES, ManifestReason.SIZE)
    policy._checked(parent)
    _require(parent.scheme == "https", ManifestReason.ORIGIN)
    with budget.slot():
        budget.charge({Resource.ATTEMPTS: 1, Resource.PARSER_UNITS: len(body)})
        try:
            text = body.decode("utf-8")
        except UnicodeError:
            raise ManifestFailure(ManifestReason.FORMAT) from None
        text = text.removeprefix('<?xml version="1.0" encoding="UTF-8"?>')
        # Deliberately deny all entity syntax, declarations and processing
        # instructions before XML parsing; no external resolver is installed.
        _require("<!" not in text and "<?" not in text and "&" not in text)
        _require(all(c in "\t\r\n" or (ord(c) >= 32 and not 127 <= ord(c) <= 159) for c in text))
        try:
            root = ET.fromstring(text, parser=ET.XMLParser(target=_BoundedTree(budget)))
        except (ET.ParseError, UnicodeError, ValueError) as exc:
            if isinstance(exc, ManifestFailure):
                raise
            raise ManifestFailure(ManifestReason.FORMAT) from None
        _node(root, "MPD", ("type", "mediaPresentationDuration", "minBufferTime"))
        _require(root.get("type") == "static")
        _time_attrs(root, ("mediaPresentationDuration", "minBufferTime"))
        _require(len(root) == 1, ManifestReason.REFERENCES)
        period = root[0]
        _node(period, "Period", ("id", "duration"))
        _time_attrs(period, ("duration",))
        period_id = _id(period.get("id"))
        _require(2 <= len(period) <= MAX_TRACKS + 1, ManifestReason.REFERENCES)
        ids, seen = {period_id}, {parent.url}
        tracks, video = [], None
        video_id = video_representation = None
        for adaptation in period:
            budget.remaining_seconds()
            _node(adaptation, "AdaptationSet", ("id", "contentType", "mimeType", "lang"))
            aid = _id(adaptation.get("id"))
            _require(aid not in ids and len(adaptation) == 1, ManifestReason.REFERENCES)
            ids.add(aid)
            representation = adaptation[0]
            _node(representation, "Representation", ("id", "bandwidth"))
            rid = _id(representation.get("id"))
            _require(rid not in ids and len(representation) == 1, ManifestReason.REFERENCES)
            ids.add(rid)
            _require(re.fullmatch(r"[1-9][0-9]{0,11}", representation.get("bandwidth", "")))
            url = representation[0]
            _node(url, "BaseURL", (), leaf=True)
            value = (url.text or "").strip()
            _require(not len(url) and 0 < len(value) <= MAX_LINE_BYTES)
            target = policy.nested(parent, value)
            _require(target.origin == parent.origin, ManifestReason.ORIGIN)
            _require(target.url not in seen, ManifestReason.REFERENCES)
            seen.add(target.url)
            content, mime = adaptation.get("contentType"), adaptation.get("mimeType")
            lang = adaptation.get("lang")
            if content == "video":
                _require(video is None, ManifestReason.REFERENCES)
                _require(mime in ("video/mp4", "video/webm") and lang is None)
                video, video_id, video_representation = target, aid, rid
            else:
                _require(content == "text" and mime in _TEXT_TYPES)
                _require(type(lang) is str and len(lang) <= 120 and _LANG.fullmatch(lang)
                         and lang.split("-")[0].lower() not in ("und", "mul", "zxx", "mis"))
                tracks.append(DashTrack(period_id, aid, rid, target, lang, mime))
        _require(video is not None and bool(tracks), ManifestReason.REFERENCES)
        budget.remaining_seconds()
        return DashDeclarations(parent, period_id, video_id, video_representation, video, tuple(tracks))
