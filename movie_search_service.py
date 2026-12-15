"""Reusable movie-search service; no Telegram or translation-engine coupling."""
from dataclasses import dataclass, field
from itertools import groupby
from language_policy import LanguageEvidence, STRICT_POLICY
from media_contracts import CandidateKind, SourceStatus
from movie_metadata import CombinedMovieResolver
from providers import (MovieIdentity, MovieQuery, ProviderError, ProviderRegistry,
                       ProviderAuthError, ProviderRateLimitError, ProviderConfigError, extract_http_url,
                       RankedCandidate, SearchOutcome, strict_language_evidence)
from subtitle_download import validate_srt, safe_failure_detail
from runtime_safety import runtime_events
from time import monotonic
from subtitle_download import download_best, _fair_candidates
from subtitle_providers import build_provider_registry
from movie_search_cache import BoundedCache

SUCCESS_TTL = 10800
EMPTY_TTL = 60


# Qualification-only limit; never truncate a ranked inventory.
MAX_MOVIE_CAPTION_CANDIDATES = 4096


class MovieInventoryError(RuntimeError):
    """Fixed diagnostic reasons; no provider response or private query."""


@dataclass(frozen=True)
class MovieCaptionTrack:
    ranked: RankedCandidate = field(repr=False)
    language: LanguageEvidence = field(repr=False)
    # Existing provider metadata does not prove human authorship.
    kind: CandidateKind = CandidateKind.UNKNOWN

    def diagnostic_fields(self):
        return {"group": self.language.group, "kind": self.kind.value}


@dataclass(frozen=True)
class MovieCaptionInventory:
    movie: MovieIdentity = field(repr=False)
    tracks: tuple[MovieCaptionTrack, ...] = field(repr=False)
    status: SourceStatus
    skipped: int
    policy: str = STRICT_POLICY

    def diagnostic_fields(self):
        return {"path": "movie", "status": self.status.value,
                "track_count": len(self.tracks), "skipped": self.skipped,
                "policy": self.policy}


def collect_movie_captions(movie, outcome, *, cancelled=lambda: False):
    """Inventory registry-admitted declarations, not validated subtitle bytes.

    Preserve exact provider-native candidates and registry tie-breaks.
    Complete means enumeration of configured providers only, not global
    coverage, download validity, release matching or translation capability.
    """
    if (not isinstance(movie, MovieIdentity) or not isinstance(outcome, SearchOutcome)
            or type(outcome.candidates) is not tuple or not callable(cancelled)):
        raise MovieInventoryError("movie_inventory_context")
    if cancelled():
        raise MovieInventoryError("movie_inventory_cancelled")
    if len(outcome.candidates) > MAX_MOVIE_CAPTION_CANDIDATES:
        raise MovieInventoryError("movie_inventory_limit")
    tracks = []
    skipped = 0
    for ranked in outcome.candidates:
        if cancelled():
            raise MovieInventoryError("movie_inventory_cancelled")
        if not isinstance(ranked, RankedCandidate) or not movie.matches(ranked.candidate.movie):
            raise MovieInventoryError("movie_inventory_identity")
        evidence = strict_language_evidence(ranked.candidate.language)
        if evidence is None or evidence.code != ranked.language.code:
            skipped += 1
            continue
        tracks.append(MovieCaptionTrack(ranked, evidence))
    # Stable language-first ranking retains existing quality tie-breaks.
    tracks.sort(key=lambda row: row.language.rank)
    ordered = []
    for _, group in groupby(tracks, key=lambda row: row.language.rank):
        # Within one strict group, round-robin the existing provider queues
        # using the same helper as the legacy downloader. Keep exact objects.
        rows = tuple(group)
        by_identity = {id(row.ranked): row for row in rows}
        for item in _fair_candidates(tuple(row.ranked for row in rows)):
            if cancelled():
                raise MovieInventoryError("movie_inventory_cancelled")
            ordered.append(by_identity[id(item)])
    if cancelled():
        raise MovieInventoryError("movie_inventory_cancelled")
    status = SourceStatus.PARTIAL if outcome.incomplete or skipped else SourceStatus.COMPLETE
    return MovieCaptionInventory(movie, tuple(ordered), status, skipped)


class MovieSearchService:
    """One process-local instance per active provider configuration.

    Successful complete searches are cached for three hours, verified empty
    searches for one minute. Partial results, failures and fallbacks after a
    failed higher-priority download are never cached for later requests.
    """
    def __init__(self, resolver=None, registry=None, cache=None):
        self.resolver = resolver if resolver is not None else CombinedMovieResolver()
        self.registry = registry if registry is not None else build_provider_registry()
        self.cache = cache if cache is not None else BoundedCache()

    def search_movies(self, query):
        if not isinstance(query, MovieQuery) or not isinstance(query.title,str) or not query.title.strip() or len(query.title)>300 or extract_http_url(query.title):
            raise ValueError("Invalid movie query")
        if query.year is not None and (type(query.year) is not int or not 1880 <= query.year <= 2099):
            raise ValueError("Invalid movie year")
        # Preserve case/punctuation for upstream query and cache key.
        key = ("movies", query.title, query.year)
        def policy(result):
            if result.incomplete:
                return 0, 0
            size = 512 + len(query.title.encode("utf-8")) + sum(
                512 + len(c.title.encode("utf-8")) + len(c.original_title.encode("utf-8"))
                for c in result.choices)
            return (SUCCESS_TTL if result.choices else EMPTY_TTL), size
        return self.cache.get_or_load(key, lambda:self.resolver.search(query), policy)

    def resolve_movie(self, matches, tmdb_id=None):
        # Check offered selection before reading any cached identity.
        choice = matches.automatic if tmdb_id is None else next(
            (c for c in matches.choices if type(tmdb_id) is type(c.selection_id) and c.selection_id==tmdb_id),None)
        if choice is None or choice not in matches.choices:
            raise ValueError("Movie selection required")
        key = ("identity",choice)
        def policy(result):
            # A verified IMDb-only identity is usable, but an unavailable
            # TMDB link must not suppress a later successful enrichment.
            if (isinstance(self.resolver, CombinedMovieResolver)
                    and self.resolver.tmdb.configured()
                    and result.tmdb_id is None):
                return EMPTY_TTL,2048
            return SUCCESS_TTL,2048
        return self.cache.get_or_load(key,lambda:self.resolver.resolve(matches,tmdb_id),policy)


    def inventory_movie_subtitles(self, movie, *, cancelled=lambda: False):
        """Inactive strict inventory API; no downloads or legacy cache changes.

        Cancellation is checked before and after existing bounded provider
        search, not an interruption of an already running provider request.
        """
        if not isinstance(movie, MovieIdentity) or not callable(cancelled):
            raise MovieInventoryError("movie_inventory_context")
        if cancelled():
            raise MovieInventoryError("movie_inventory_cancelled")
        outcome = self.registry.search(movie)
        return collect_movie_captions(movie, outcome, cancelled=cancelled)

    def find_subtitle(self, movie):
        if not isinstance(movie,MovieIdentity):
            raise ValueError("Verified movie identity required")
        key = ("subtitle",movie)
        def load():
            # Search every configured provider before attempting downloads.
            # Partial or failed results must not be represented as no matches.
            started = monotonic()
            try:
                result = self.registry.search(movie)
            except ProviderConfigError:
                runtime_events.record("movie", "search", "blocked",
                                      detail="no_provider_configured", elapsed=monotonic()-started)
                raise
            except ProviderError as exc:
                runtime_events.record("movie", "search", exc.reason,
                                      detail=safe_failure_detail(exc), elapsed=monotonic()-started)
                raise
            except Exception:
                runtime_events.record("movie", "search", "internal_error",
                                      detail="internal", elapsed=monotonic()-started)
                raise
            count = len(result.candidates)
            state = "partial" if result.incomplete else ("ok" if count else "no_valid_results")
            detail = ("discovery_incomplete" if result.incomplete else
                      "candidate_available" if count else "candidate_missing")
            runtime_events.record("movie", "search", state, detail=detail,
                                  count=count, elapsed=monotonic()-started)
            if not result.candidates:
                if result.incomplete:
                    raise ProviderError("Incomplete subtitle search")
                return None
            started = monotonic()
            try:
                selected = download_best(result)
            except ProviderError:
                runtime_events.record("movie", "download", "failed",
                                      detail="candidate_download_failed", elapsed=monotonic()-started)
                raise
            except Exception:
                runtime_events.record("movie", "download", "internal_error",
                                      detail="internal", elapsed=monotonic()-started)
                raise
            runtime_events.record("movie", "download", "partial" if selected.incomplete else "ok",
                                  detail="candidate_download_partial" if selected.incomplete else "",
                                  count=selected.failed, byte_count=len(selected.data),
                                  elapsed=monotonic()-started)
            return selected
        def policy(result):
            if result is None:
                return EMPTY_TTL,1024
            if result.incomplete:
                return 0,0
            return SUCCESS_TTL,len(result.data)+4096
        return self.cache.get_or_load(key,load,policy)

    def probe_providers(self):
        """Explicit live probe, independent of normal cache and global ranking.

        Verify a fixed public test title. Never print response bodies, URLs,
        credentials, subtitle text or exception messages. Try at most two
        distinct files per provider; stop on success, quota, auth or internal error.
        """
        labels = {"ok": "ناجح", "partial": "نتائج جزئية",
                  "no_valid_results": "لا نتائج مقبولة", "not_configured": "غير مهيأ",
                  "auth_error": "فشل المصادقة", "rate_limited": "حد الطلبات",
                  "provider_error": "خطأ في الخدمة أو الاستجابة",
                  "internal_error": "خطأ داخلي"}
        names = {"subdl": "Subdl", "subsource": "SubSource", "wyzie": "Wyzie",
                 "opensubtitles": "OpenSubtitles API", "podnapisi": "Podnapisi", "subtis": "Subtis (Subliminal)"}
        def reason(exc):
            return labels.get(getattr(exc, "reason", ""), labels["internal_error"])
        lines = ["فحص اتصال حقيقي — Inception (2010)"]
        start = monotonic()
        try:
            tmdb = self.resolver.tmdb if isinstance(self.resolver, CombinedMovieResolver) else self.resolver
            matches = tmdb.search(MovieQuery("Inception", 2010))
            if not any(c.tmdb_id == 27205 for c in matches.choices):
                raise ProviderError("Known fixture missing")
            movie = tmdb.resolve(matches, 27205)
            if movie.tmdb_id != 27205 or movie.imdb_id != "tt1375666":
                raise ProviderError("Known fixture identity mismatch")
            lines.append(f"TMDB: ناجح ({monotonic()-start:.1f}s)")
        except Exception as exc:
            lines.append("TMDB: " + reason(exc))
            # Test providers independently even if TMDB fails; fixed fixture
            # only, never used as a fallback for arbitrary user queries.
            movie = MovieIdentity("Inception",2010,27205,"tt1375666")
            lines.append("استُخدمت هوية فيلم الاختبار الثابتة لفحص بقية المصادر.")
        if isinstance(self.resolver, CombinedMovieResolver):
            started = monotonic()
            try:
                item = self.resolver.omdb.by_id("tt1375666",2010)
                if item is None or item.imdb_id != "tt1375666":
                    raise ProviderError("Known fixture identity mismatch")
                lines.append(f"OMDb: ناجح ({monotonic()-started:.1f}s)")
            except Exception as exc:
                lines.append("OMDb: " + reason(exc))
        for provider in self.registry.providers:
            if provider.key not in names:
                continue
            started = monotonic()
            label = names[provider.key]
            try:
                if not provider.configured():
                    lines.append(label + ": غير مهيأ")
                    continue
                outcome = ProviderRegistry([provider]).search(movie)
                status = labels.get(outcome.notes[0][1], labels["internal_error"])
                lines.append(f"{label}: {status} | نتائج مقبولة: {len(outcome.candidates)} | {monotonic()-started:.1f}s")
                detail = dict(outcome.details).get(provider.key)
                if detail:
                    lines.append("  تشخيص: " + detail)
                if not outcome.candidates:
                    continue
                # A single bad payload/link is not proof that a source cannot
                # deliver any file. Try one alternative only after a recoverable
                # failure, keeping the normal language priority and identity checks.
                # Prefer a different upstream source of the same priority when
                # available, otherwise the next ranked candidate.
                first = outcome.candidates[0]
                alternatives = [item for item in outcome.candidates[1:]
                                if item.candidate.subtitle_id != first.candidate.subtitle_id]
                second = next((item for item in alternatives
                               if item.language.priority == first.language.priority
                               and first.candidate.upstream_source
                               and item.candidate.upstream_source
                               and item.candidate.upstream_source != first.candidate.upstream_source),
                              alternatives[0] if alternatives else None)
                samples = [first] + ([second] if second is not None else [])
                for index, ranked in enumerate(samples, 1):
                    start_download = monotonic()
                    try:
                        data = validate_srt(provider.download(ranked.candidate), ranked.language.code)
                        elapsed = monotonic()-start_download
                        runtime_events.record(provider.key, "download", "ok", count=len(data), elapsed=elapsed)
                        lines.append(f"  تنزيل: ناجح | {ranked.language.code} | {len(data)} bytes | {elapsed:.1f}s | محاولة {index}")
                        if index > 1:
                            lines.append("  نجحت عينة بديلة بعد فشل الأولى؛ قابلية التنزيل جزئية.")
                        break
                    except Exception as exc:
                        elapsed = monotonic()-start_download
                        detail = safe_failure_detail(exc)
                        state = exc.reason if isinstance(exc, ProviderError) else "internal_error"
                        runtime_events.record(provider.key, "download", state,
                                              detail=detail, elapsed=elapsed)
                        lines.append(f"  تنزيل: {reason(exc)} | {detail} | محاولة {index} | {elapsed:.1f}s")
                        if not isinstance(exc, ProviderError) or isinstance(
                                exc, (ProviderAuthError, ProviderRateLimitError, ProviderConfigError)):
                            break
            except Exception as exc:
                lines.append(label + ": " + reason(exc))
        lines.append("فحص حتى عينتين لكل مصدر عند فشل الأولى، وليس ضماناً لكل الأفلام. لم يُرسل محتوى الملفات أو المفاتيح.")
        return "\n".join(lines)
