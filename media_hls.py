"""Offline inspection of a narrow RFC 8216 master-playlist subtitle subset.

No child fetches, key loading, recursive expansion or playback. A variant
and its associated subtitle renditions are declarations only, not proof of
identity, finite duration, absence of encryption, or download authority.
"""
from dataclasses import dataclass, field
import re

from media_budget import JobBudget, Resource
from media_contracts import SourceStatus
from media_manifest import MAX_MANIFEST_BYTES, MAX_LINE_BYTES, ManifestFailure, ManifestReason
from media_security import NetworkPolicy, Target

MAX_RENDITIONS = 16
MAX_MASTER_LINES = MAX_RENDITIONS + 4
_MAX_ATTRIBUTES = 9
_ATTR = re.compile(r'([A-Z][A-Z0-9-]*)=("[^"]*"|[A-Za-z0-9.-]+)')
_LANG = re.compile(r"[A-Za-z]{2,3}(?:-[A-Za-z]{4})?(?:-(?:[A-Za-z]{2}|[0-9]{3}))?(?:-(?:[A-Za-z0-9]{5,8}|[0-9][A-Za-z0-9]{3}))*")
_MEDIA_KEYS = frozenset(("TYPE", "GROUP-ID", "NAME", "LANGUAGE", "URI",
                         "DEFAULT", "AUTOSELECT", "FORCED"))
_STREAM_KEYS = frozenset(("BANDWIDTH", "SUBTITLES"))


def _require(ok, reason=ManifestReason.FORMAT):
    if not ok:
        raise ManifestFailure(reason)


def _attrs(value):
    result = {}
    pos = 0
    while pos < len(value):
        match = _ATTR.match(value, pos)
        _require(match is not None)
        key, raw = match.groups()
        _require(key not in result and len(result) < _MAX_ATTRIBUTES)
        result[key] = raw
        pos = match.end()
        if pos == len(value):
            break
        _require(value[pos] == "," and pos + 1 < len(value))
        pos += 1
    _require(bool(result))
    return result


def _quoted(attrs, key, limit):
    raw = attrs.get(key, "")
    _require(raw.startswith('"') and raw.endswith('"'))
    value = raw[1:-1]
    _require(0 < len(value) <= limit and value == value.strip())
    return value


@dataclass(frozen=True)
class HlsSubtitle:
    group_id: str = field(repr=False)
    name: str = field(repr=False)
    language_tag: str = field(repr=False)
    target: Target = field(repr=False)
    forced: bool = False


@dataclass(frozen=True)
class HlsDeclarations:
    master: Target = field(repr=False)
    variant: Target = field(repr=False)
    subtitles: tuple[HlsSubtitle, ...] = field(repr=False)
    status: SourceStatus = SourceStatus.PARTIAL

    def diagnostic_fields(self):
        return {"adapter": "hls_subtitle_declarations", "status": self.status.value,
                "track_count": len(self.subtitles)}


def inspect_hls_subtitle_declarations(policy, parent, body, *, budget):
    """Accept one declared variant and exactly its referenced subtitle group.

    Caller supplies already authorized ASCII master-playlist bytes. Unknown
    tags, alternate groups/variants, URI-less tracks, session keys, media
    playlist tags and ambiguous references are rejected. Child playlists
    still require separate authorization, finite-duration/content checks,
    DRM rejection and network qualification before any later use.
    """
    _require(type(policy) is NetworkPolicy and type(parent) is Target
             and type(body) is bytes and type(budget) is JobBudget, ManifestReason.INVALID)
    _require(0 < len(body) <= MAX_MANIFEST_BYTES, ManifestReason.SIZE)
    policy._checked(parent)
    _require(parent.scheme == "https", ManifestReason.ORIGIN)
    with budget.slot():
        budget.charge({Resource.ATTEMPTS: 1, Resource.PARSER_UNITS: len(body)})
        try:
            text = body.decode("ascii").replace("\r\n", "\n")
        except UnicodeError:
            raise ManifestFailure(ManifestReason.FORMAT) from None
        _require(all(c == "\n" or 32 <= ord(c) <= 126 for c in text))
        lines = text.removesuffix("\n").split("\n")
        _require(len(lines) <= MAX_MASTER_LINES, ManifestReason.SIZE)
        _require(all(0 < len(line) <= MAX_LINE_BYTES for line in lines), ManifestReason.SIZE)
        _require(lines[0] == "#EXTM3U")
        tracks, names, seen = [], set(), {parent.url}
        group = None
        variant = None
        version_seen = False
        default_seen = False

        def reference(value):
            target = policy.nested(parent, value)
            _require(target.origin == parent.origin, ManifestReason.ORIGIN)
            _require(target.url not in seen, ManifestReason.REFERENCES)
            seen.add(target.url)
            return target

        i = 1
        while i < len(lines):
            budget.remaining_seconds()
            line = lines[i]
            if re.fullmatch(r"#EXT-X-VERSION:[1-9]", line):
                _require(not version_seen and not tracks and variant is None)
                version_seen = True
            elif line.startswith("#EXT-X-MEDIA:"):
                _require(variant is None)
                _require(len(tracks) < MAX_RENDITIONS, ManifestReason.REFERENCES)
                attrs = _attrs(line.partition(":")[2])
                _require(not set(attrs) - _MEDIA_KEYS and attrs.get("TYPE") == "SUBTITLES")
                track_group = _quoted(attrs, "GROUP-ID", 80)
                name = _quoted(attrs, "NAME", 120)
                language = _quoted(attrs, "LANGUAGE", 120)
                _require(_LANG.fullmatch(language) and language.split("-")[0].lower()
                         not in ("und", "mul", "zxx", "mis"))
                _require(group is None or track_group == group, ManifestReason.REFERENCES)
                group = track_group
                _require(name not in names, ManifestReason.REFERENCES)
                names.add(name)
                for key in ("DEFAULT", "AUTOSELECT", "FORCED"):
                    _require(attrs.get(key, "NO") in ("YES", "NO"))
                if attrs.get("DEFAULT") == "YES":
                    _require(not default_seen and attrs.get("AUTOSELECT") == "YES")
                    default_seen = True
                target = reference(_quoted(attrs, "URI", MAX_LINE_BYTES))
                tracks.append(HlsSubtitle(group, name, language, target, attrs.get("FORCED") == "YES"))
            elif line.startswith("#EXT-X-STREAM-INF:"):
                _require(variant is None and bool(tracks) and i + 2 == len(lines),
                         ManifestReason.REFERENCES)
                attrs = _attrs(line.partition(":")[2])
                _require(set(attrs) == _STREAM_KEYS
                         and re.fullmatch(r"[1-9][0-9]{0,11}", attrs["BANDWIDTH"]))
                _require(_quoted(attrs, "SUBTITLES", 80) == group, ManifestReason.REFERENCES)
                i += 1
                _require(not lines[i].startswith("#"))
                variant = reference(lines[i])
            else:
                raise ManifestFailure(ManifestReason.FORMAT)
            i += 1
        _require(variant is not None and bool(tracks), ManifestReason.REFERENCES)
        budget.remaining_seconds()
        return HlsDeclarations(parent, variant, tuple(tracks))
