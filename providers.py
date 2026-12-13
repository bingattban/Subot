"""Provider-neutral movie subtitle search foundation.

This module is deliberately not connected to the running Telegram bot yet.
Search returns original subtitles, never machine-translates them.
Provider adapters must verify identity, validate downloads, and raise ProviderError
for recoverable network, authentication, quota, or malformed-response failures.
"""
from abc import ABC, abstractmethod
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import lru_cache
import re
import logging
from time import monotonic
from typing import Optional, Sequence
import pycountry
from runtime_safety import runtime_events
from language_policy import LEGACY_PRIORITY, LEGACY_POLICY, STRICT_POLICY, legacy_rank, classify_language

LANGUAGE_PRIORITY = LEGACY_PRIORITY
_ARABIC_NAMES = dict(zip(LANGUAGE_PRIORITY, (
    "العربية", "الإنجليزية", "الفرنسية", "الألمانية",
    "الإسبانية", "الروسية", "اليابانية",
)))
_ALIASES = {
    "arb": "ar", "عربي": "ar", "العربية": "ar",
    "jp": "ja", "castilian": "es", "latin american spanish": "es",
    "brazilian": "pt", "brazilian portuguese": "pt", "pb": "pt", "pob": "pt",
    "farsi": "fa", "simplified chinese": "zh", "traditional chinese": "zh",
    "filipino": "fil",
}
_ALIASES.update({name: code for code, name in _ARABIC_NAMES.items()})
_URL = re.compile(r"https?://[^\s]+", re.IGNORECASE)
_YEAR = re.compile(r"^(?P<title>.+?)\s+(?P<year>(?:18[89]\d|19\d{2}|20\d{2}))$")
_WRAPPED_YEAR = re.compile(r"^(?P<title>.+?)\s*[\(\[](?P<year>(?:18[89]\d|19\d{2}|20\d{2}))[\)\]]$")


@dataclass(frozen=True)
class MovieQuery:
    title: str
    year: Optional[int] = None


def extract_http_url(text: str) -> Optional[str]:
    """Preserve standalone URLs byte-for-byte after trimming outer whitespace."""
    text = text.strip()
    match = _URL.search(text)
    return match.group() if match else None


def parse_movie_query(text: str) -> Optional[MovieQuery]:
    """Never reinterpret a URL as a movie query; keep numeric titles intact."""
    if extract_http_url(text):
        return None
    title = " ".join(text.split())
    if not title or len(title) > 300:
        return None
    match = _WRAPPED_YEAR.fullmatch(title) or _YEAR.fullmatch(title)
    if match:
        return MovieQuery(match["title"].strip(), int(match["year"]))
    return MovieQuery(title)


@dataclass(frozen=True)
class Language:
    code: str
    name: str
    arabic_name: str = ""

    @property
    def priority(self) -> int:
        return legacy_rank(self.code)

    def priority_for(self, policy=LEGACY_POLICY):
        if policy == LEGACY_POLICY:
            return self.priority
        if policy != STRICT_POLICY:
            raise ValueError("Unknown language policy")
        evidence = classify_language(self.code, normalize_language)
        if evidence is None:
            raise ValueError("Unqualified language")
        return evidence.rank

    @property
    def label(self) -> str:
        return f"{self.arabic_name} ({self.name})" if self.arabic_name else self.name


@lru_cache(maxsize=1)
def _alternate_language_names():
    """Index optional names without assuming pycountry provides those indices."""
    names = {}
    for item in pycountry.languages:
        for field in ("common_name", "inverted_name"):
            name = getattr(item, field, None)
            if not name:
                continue
            key = " ".join(name.casefold().split())
            if key not in names:
                names[key] = item
            elif names[key] is not None and names[key].alpha_3 != item.alpha_3:
                names[key] = None  # Ambiguous alias: do not guess.
    return names


def normalize_language(raw: str) -> Optional[Language]:
    """Resolve ISO aliases and regional codes; never invent a name for an unknown code."""
    if not isinstance(raw, str) or not raw.strip() or len(raw) > 120:
        return None
    value = " ".join(raw.strip().casefold().split())
    value = _ALIASES.get(value, value)
    if re.fullmatch(r"[a-z]{2,3}(?:[-_][a-z0-9]{2,8})+", value):
        value = value.replace("_", "-").split("-")[0]
    value = _ALIASES.get(value, value)
    # ISO codes must use exact indexed fields. Generic lookup may match a
    # different language name or inverted name before the intended code.
    # In particular, "en" must resolve to English, never En (enc).
    if re.fullmatch(r"[a-z]{2}", value):
        item = pycountry.languages.get(alpha_2=value)
    elif re.fullmatch(r"[a-z]{3}", value):
        item = (pycountry.languages.get(alpha_3=value)
                or pycountry.languages.get(bibliographic=value))
    else:
        # Canonical names have an index; optional names are not indexed in
        # pycountry 24.6.1. Avoid KeyError for unknown language names.
        item = pycountry.languages.get(name=value)
        if item is None:
            item = _alternate_language_names().get(value)
    if item is None:
        return None
    if item.alpha_3 in {"und", "mul", "zxx", "mis"}:
        return None
    code = getattr(item, "alpha_2", item.alpha_3)
    return Language(code, item.name, _ARABIC_NAMES.get(code, ""))


def strict_language_evidence(raw):
    """Preserve raw track language information for future qualified ranking."""
    return classify_language(raw, normalize_language)


@dataclass(frozen=True)
class MovieIdentity:
    """Canonical identity established by a trusted metadata resolver."""
    title: str
    year: Optional[int] = None
    tmdb_id: Optional[int] = None
    imdb_id: Optional[str] = None
    aliases: tuple[str, ...] = ()

    def __post_init__(self):
        if self.tmdb_id is not None and (type(self.tmdb_id) is not int or self.tmdb_id <= 0):
            raise ValueError("Invalid TMDB ID")
        if self.imdb_id is not None and not re.fullmatch(r"tt[0-9]{7,}", self.imdb_id):
            raise ValueError("Invalid IMDb ID")
        if self.tmdb_id is None and self.imdb_id is None:
            raise ValueError("At least one verified movie ID is required")

    def matches(self, other: "MovieIdentity") -> bool:
        if self.year is not None and other.year is not None and self.year != other.year:
            return False
        shared = False
        for name in ("tmdb_id", "imdb_id"):
            left, right = getattr(self, name), getattr(other, name)
            if left is not None and right is not None:
                if left != right:
                    return False
                shared = True
        return shared


@dataclass(frozen=True)
class SubtitleCandidate:
    movie: MovieIdentity
    language: str
    subtitle_id: str
    release: str = ""
    downloads: int = 0
    hearing_impaired: bool = False
    upstream_source: str = ""
    authenticated_download: bool = False


class ProviderError(RuntimeError):
    """Recoverable provider failure. Raw error details are never displayed."""
    reason = "provider_error"

    def __init__(self, *args, http_status=None):
        super().__init__(*args)
        self.http_status = http_status if type(http_status) is int and 100 <= http_status <= 599 else None


class ProviderRateLimitError(ProviderError):
    reason = "rate_limited"


class ProviderAuthError(ProviderError):
    reason = "auth_error"


class ProviderConfigError(ProviderError):
    reason = "not_configured"


class SubtitleProvider(ABC):
    """Implement search and validated download for Subdl, SubSource or future APIs.

    search must enumerate all available languages for the canonical movie ID,
    following pagination. Do not filter to Arabic. Return provider-native IDs;
    download must validate content, size, and source before returning bytes.
    """
    key: str

    @abstractmethod
    def configured(self) -> bool:
        raise NotImplementedError

    @abstractmethod
    def search(self, movie: MovieIdentity) -> Sequence[SubtitleCandidate]:
        raise NotImplementedError

    @abstractmethod
    def download(self, candidate: SubtitleCandidate) -> bytes:
        raise NotImplementedError


@dataclass(frozen=True)
class RankedCandidate:
    provider: SubtitleProvider
    candidate: SubtitleCandidate
    language: Language


@dataclass(frozen=True)
class SearchOutcome:
    candidates: tuple[RankedCandidate, ...]
    notes: tuple[tuple[str, str], ...]
    incomplete: bool
    details: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class ProviderBatch:
    """Partial enumeration retains usable candidates but never claims completeness."""
    candidates: tuple[SubtitleCandidate, ...]
    incomplete: bool = False
    detail: str = ""


class ProviderRegistry:
    """Global language priority precedes quality and provider order.

    Search all active sources; a failure must not be mistaken for confirmed
    absence of a higher-priority language. No network calls occur on import.
    """
    def __init__(self, providers: Sequence[SubtitleProvider]):
        self.providers = tuple(providers)
        keys = [p.key for p in self.providers]
        if len(set(keys)) != len(keys):
            raise ValueError("Duplicate provider keys")

    @staticmethod
    def _search_one(index, provider, movie):
        started = monotonic()
        ranked = []
        detail = ""
        try:
            found = provider.search(movie)
            partial = isinstance(found, ProviderBatch) and found.incomplete
            if isinstance(found, ProviderBatch):
                # Only locally defined, numeric aggregate summaries are exposed.
                if isinstance(found.detail, str) and re.fullmatch(r"(?:rows=[0-9]{1,7} accepted=[0-9]{1,7} rejected_path=[0-9]{1,7} rejected_episode=[0-9]{1,7} rejected_language=[0-9]{1,7}|pagination_unknown|pagination_inconsistent|page_limit)", found.detail):
                    detail = found.detail
                elif (provider.key == "subtis" and isinstance(found.detail, str)
                      and found.detail in {"subtis_identity_missing", "subtis_titles_incomplete",
                                           "subtis_title_unmatched", "subtis_title_ambiguous",
                                           "subtis_listing_partial"}):
                    detail = found.detail
                found = found.candidates
            seen = set()
            rejected = dict.fromkeys(("candidate_shape_invalid", "wrong_movie", "language",
                                      "candidate_id_missing", "candidate_duplicate"), 0)
            for item in found:
                if not isinstance(item, SubtitleCandidate):
                    rejected["candidate_shape_invalid"] += 1
                    continue
                if not movie.matches(item.movie):
                    rejected["wrong_movie"] += 1
                    continue
                lang = normalize_language(item.language)
                if not lang:
                    rejected["language"] += 1
                    continue
                if not item.subtitle_id:
                    rejected["candidate_id_missing"] += 1
                    continue
                if item.subtitle_id in seen:
                    rejected["candidate_duplicate"] += 1
                    continue
                seen.add(item.subtitle_id)
                downloads = item.downloads if type(item.downloads) is int else 0
                exact_year = movie.year is not None and item.movie.year == movie.year
                score = (lang.priority, not exact_year, bool(item.hearing_impaired),
                         -max(0, downloads), index)
                ranked.append((score, RankedCandidate(provider, item, lang)))
            for reason, count in rejected.items():
                if count:
                    runtime_events.record(provider.key, "search", "blocked", detail=reason, count=count)
        except ProviderError as exc:
            logging.getLogger(__name__).warning("Subtitle source %s search failed: %s (%.2fs)",
                provider.key, type(exc).__name__, monotonic()-started)
            from subtitle_download import safe_failure_detail
            detail = safe_failure_detail(exc)
            runtime_events.record(provider.key, "search", exc.reason, detail=detail, elapsed=monotonic()-started)
            # Preserve the direct error for classification. Only a fixed safe
            # relay diagnostic may accompany it in the explicit provider probe.
            relay = getattr(exc, "relay_detail", None)
            if provider.key == "podnapisi" and isinstance(relay, str) and re.fullmatch(
                    r"(?:disabled|invalid_request|dns|timeout|transport|tls|http|auth|quota|redirect|invalid_json|size)(?: HTTP [1-5][0-9]{2})?", relay):
                detail += " | relay: " + relay
                worker = getattr(exc, "relay_worker_detail", None)
                if isinstance(worker, str) and re.fullmatch(
                        r"worker_(?:route|method|auth|content_type|request|operation|upstream|upstream_redirect|upstream_server|upstream_other|timeout|transport|schema|size|response) HTTP [1-5][0-9]{2}", worker):
                    detail += " | " + worker
            return [], (provider.key, exc.reason), True, detail
        except Exception as exc:
            # A defective adapter must not hide the results of other providers.
            logging.getLogger(__name__).warning("Subtitle source %s search failed: %s (%.2fs)",
                provider.key, type(exc).__name__, monotonic()-started)
            runtime_events.record(provider.key, "search", "internal_error", detail="internal", elapsed=monotonic()-started)
            return [], (provider.key, "internal_error"), True, "internal"
        note = (provider.key, "partial" if partial else ("ok" if ranked else "no_valid_results"))
        logging.getLogger(__name__).info("Subtitle source %s: candidates=%d partial=%s elapsed=%.2fs",
            provider.key, len(ranked), partial, monotonic()-started)
        runtime_events.record(provider.key, "search", note[1], detail=detail, count=len(ranked), elapsed=monotonic()-started)
        return ranked, note, partial, detail

    def search(self, movie: MovieIdentity) -> SearchOutcome:
        active = [(i, p) for i,p in enumerate(self.providers) if p.configured()]
        if not active:
            raise ProviderConfigError("No subtitle provider configured")
        # A bounded worker pool per query. Wait for every configured source
        # before ranking; completion order must never decide the language.
        results = {}
        if len(active) == 1:
            i,p = active[0]
            results[i] = self._search_one(i,p,movie)
        else:
            with ThreadPoolExecutor(max_workers=min(3,len(active)),
                                    thread_name_prefix="subtitle-search") as pool:
                futures = {i:pool.submit(self._search_one,i,p,movie) for i,p in active}
                results = {i:future.result() for i,future in futures.items()}
        ranked, notes, details = [], [], []
        incomplete = False
        for i,p in enumerate(self.providers):
            if i not in results:
                notes.append((p.key,"not_configured"))
                continue
            items,note,partial,detail = results[i]
            if detail:
                details.append((p.key, detail))
            ranked.extend(items)
            notes.append(note)
            incomplete = incomplete or partial
        ranked.sort(key=lambda row: row[0])
        return SearchOutcome(tuple(row[1] for row in ranked), tuple(notes), incomplete, tuple(details))
