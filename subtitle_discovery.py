"""Job-bound primary caption inventory, without acquisition or translation.

Preliminary declarations only: a verified video context does not verify
caption bytes, language, timing or access. Never pass an index from an old
snapshot to a refreshed downloader without revalidating exact evidence.
"""
from dataclasses import dataclass, field
import re
import hashlib
import json

from language_policy import LanguageEvidence, STRICT_POLICY
from media_contracts import CaptionFormat, CandidateKind, SourceStatus
from media_resolver import DiscoveryRequest
from providers import strict_language_evidence
from runtime_safety import public_url_syntax
from video_duration import require_video_info, duration_seconds
from video_selection import candidate_from_info

# Qualification-only ceilings, not production acquisition defaults.
MAX_TRACK_KEYS = 128
MAX_TRACK_ROWS = 512
_FORMATS = ("srt", "vtt", "ass", "ssa", "ttml")
_SOURCES = ("subtitles", "automatic_captions")
_RESTRICTED = ("private", "premium_only", "subscriber_only", "needs_auth")
_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")


class InventoryFailure(RuntimeError):
    """Fixed diagnostic reasons only."""


@dataclass(frozen=True)
class PrimaryCaptionTrack:
    source: str
    track_key: str = field(repr=False)
    row_index: int = field(repr=False)
    language: LanguageEvidence = field(repr=False)
    format: CaptionFormat
    kind: CandidateKind
    locator_fingerprint: str | None = field(default=None, repr=False)

    def diagnostic_fields(self):
        return {"source": self.source, "group": self.language.group,
                "format": self.format.value, "kind": self.kind.value}


@dataclass(frozen=True)
class PrimaryCaptionInventory:
    request: DiscoveryRequest = field(repr=False)
    tracks: tuple[PrimaryCaptionTrack, ...] = field(repr=False)
    skipped: int
    observed_sources: tuple[str, ...]
    duration: float | None = field(default=None, repr=False)
    status: SourceStatus = SourceStatus.PARTIAL
    policy: str = STRICT_POLICY

    def diagnostic_fields(self):
        return {"source": "yt_dlp", "status": self.status.value,
                "track_count": len(self.tracks), "skipped": self.skipped,
                "observed_source_count": len(self.observed_sources),
                "policy": self.policy}



def _plain_locator(track):
    """Only the simple HTTPS sidecar subset is eligible for exact rebinding.

    Headers, fragments, inline data and unknown acquisition directives stay
    preliminary. URL syntax alone is not network authorization.
    """
    allowed = {"ext", "url", "name", "protocol", "has_drm", "availability"}
    if not set(track).issubset(allowed):
        return None
    url = track.get("url")
    if (type(url) is not str or not url.lower().startswith("https://")
            or len(url) > 8192 or not public_url_syntax(url)
            or track.get("protocol") not in (None, "https")
            or track.get("has_drm") not in (None, False)
            or track.get("availability") not in (None, "public")):
        return None
    if "name" in track and (type(track["name"]) is not str or len(track["name"]) > 256):
        return None
    if "has_drm" in track and type(track["has_drm"]) is not bool:
        return None
    encoded = json.dumps(track, sort_keys=True, ensure_ascii=True,
                         separators=(",", ":")).encode("ascii")
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class ExactCaptionLocator:
    """Private, job-local declaration for a future qualified transport only."""
    request: DiscoveryRequest = field(repr=False)
    track: PrimaryCaptionTrack = field(repr=False)
    url: str = field(repr=False)

    def diagnostic_fields(self):
        return self.track.diagnostic_fields()


def collect_primary_captions(request, info, *, current_job_id, cancelled=lambda: False):
    """Read an existing verified primary metadata snapshot, with no I/O.

    Keep every distinct row index, exact language key, source and format;
    never merge manual/automatic tracks or guess an unsupported language.
    Source map 'subtitles' is not proof of human authorship. Preliminary
    ordering is language-first; actual admitted-candidate ranking follows
    independent validation. All results remain PARTIAL, even an empty
    inventory; other applicable sources have not yet been evaluated.
    """
    if (type(request) is not DiscoveryRequest or request.expected_identity is None
            or type(current_job_id) is not str or current_job_id != request.job_id
            or type(info) is not dict or not callable(cancelled)):
        raise InventoryFailure("caption_inventory_context")

    def check():
        if cancelled():
            raise InventoryFailure("caption_inventory_cancelled")

    check()
    require_video_info(info)
    candidate = candidate_from_info(info, request.url)
    if candidate is None or candidate.identity != request.expected_identity:
        raise InventoryFailure("caption_inventory_identity")

    tracks, observed = [], []
    keys = rows = skipped = 0
    for source in _SOURCES:
        check()
        mapping = info.get(source)
        if mapping is None:
            continue
        if type(mapping) is not dict:
            skipped += 1
            continue
        observed.append(source)
        keys += len(mapping)
        if keys > MAX_TRACK_KEYS:
            raise InventoryFailure("caption_inventory_limit")
        for raw, variants in mapping.items():
            check()
            if type(variants) is not list:
                skipped += 1
                continue
            rows += len(variants)
            if rows > MAX_TRACK_ROWS:
                raise InventoryFailure("caption_inventory_limit")
            language = (strict_language_evidence(raw)
                        if type(raw) is str and _KEY.fullmatch(raw) and raw.lower() != "all"
                        else None)
            if language is None:
                skipped += len(variants) or 1
                continue
            for index, track in enumerate(variants):
                check()
                if type(track) is not dict:
                    skipped += 1
                    continue
                ext = track.get("ext")
                if (type(ext) is not str or ext not in _FORMATS
                        or track.get("has_drm") or track.get("availability") in _RESTRICTED):
                    skipped += 1
                    continue
                url = track.get("url")
                inline = track.get("data")
                if (url is not None and (type(url) is not str or len(url) > 8192
                                         or not public_url_syntax(url))
                        or (url is None and (type(inline) is not str or not inline))):
                    skipped += 1
                    continue
                kind = (CandidateKind.AUTOMATIC if source == "automatic_captions"
                        else CandidateKind.UNKNOWN)
                tracks.append(PrimaryCaptionTrack(source, raw, index, language,
                                                 CaptionFormat(ext), kind, _plain_locator(track)))
    tracks.sort(key=lambda row: (row.language.rank,
                                 row.kind is not CandidateKind.AUTOMATIC,
                                 row.language.code, row.track_key,
                                 _FORMATS.index(row.format.value), row.row_index))
    check()
    return PrimaryCaptionInventory(request, tuple(tracks), skipped, tuple(observed),
                                   duration_seconds(info.get("duration")))


def revalidate_primary_caption(inventory, selected, fresh_info, *, current_job_id,
                               cancelled=lambda: False):
    """Bind the exact selected sidecar to a refreshed verified snapshot.

    Reject changed locator, source, key, row, format, language, identity or
    duration rather than silently substituting another declaration. No fetch,
    download or authorization is performed. A later transport must enforce
    the existing egress, resource and content gates independently.
    """
    if (type(inventory) is not PrimaryCaptionInventory
            or type(selected) is not PrimaryCaptionTrack
            or selected not in inventory.tracks
            or selected.locator_fingerprint is None
            or inventory.policy != STRICT_POLICY):
        raise InventoryFailure("caption_revalidation_context")
    current = collect_primary_captions(inventory.request, fresh_info,
                                       current_job_id=current_job_id, cancelled=cancelled)
    if current.duration != inventory.duration or selected not in current.tracks:
        raise InventoryFailure("caption_revalidation_changed")
    # Retrieve only the exact row and recheck its digest immediately.
    track = fresh_info[selected.source][selected.track_key][selected.row_index]
    if _plain_locator(track) != selected.locator_fingerprint:
        raise InventoryFailure("caption_revalidation_changed")
    if cancelled():
        raise InventoryFailure("caption_inventory_cancelled")
    return ExactCaptionLocator(inventory.request, selected, track["url"])
