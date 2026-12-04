"""Search and validated downloads for Subdl, SubSource and Wyzie.

These adapters remain isolated from the running Telegram bot.
"""
import http.client
import json
import logging
import os
import re
import ssl
import unicodedata
from urllib.parse import urlencode, urlsplit
from subtitle_download import request_bytes, validate_payload, _PATHS, safe_failure_detail
from collections import Counter

from providers import (
    LANGUAGE_PRIORITY, MovieIdentity, ProviderAuthError, ProviderBatch,
    ProviderConfigError, ProviderError, ProviderRateLimitError,
    SubtitleCandidate, SubtitleProvider, ProviderRegistry, normalize_language,
)

MAX_JSON = 4 * 1024 * 1024
MAX_PAGES = 5
SUBDL_LIMIT = 30
# Bind each path to its own fixed host; credentials never follow redirects.
API_ENDPOINTS = {
    ("api.subdl.com", "/api/v1/subtitles"),
    ("api.subsource.net", "/api/v1/movies/search"),
    ("api.subsource.net", "/api/v1/subtitles"),
    ("sub.wyzie.io", "/search"),
}
_SAFE_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_SUBDL_PATH = _PATHS["dl.subdl.com"]


def request_json(host, path, params, headers):
    if (host, path) not in API_ENDPOINTS:
        raise ProviderError("Unapproved API endpoint")
    conn = http.client.HTTPSConnection(host, timeout=10, context=ssl.create_default_context())
    try:
        conn.request("GET", path + "?" + urlencode(params), headers=headers)
        res = conn.getresponse()
        logging.getLogger(__name__).info("Subtitle API %s HTTP %d", host, res.status)
        if res.status in (401, 403):
            raise ProviderAuthError("Provider authorization failed")
        if res.status in (402, 429):
            raise ProviderRateLimitError("Provider rate limit")
        if res.status == 404 and host == "sub.wyzie.io" and path == "/search":
            raw = res.read(16385)
            if isinstance(raw, bytes) and len(raw) <= 16384:
                try:
                    error = json.loads(raw)
                except (ValueError, RecursionError):
                    error = None
                if isinstance(error, dict) and error.get("message") == "No subtitles found":
                    return []
        if res.status != 200:
            raise ProviderError("Provider HTTP failure")
        data = res.read(MAX_JSON + 1)
        if len(data) > MAX_JSON:
            raise ProviderError("Provider response too large")
        return json.loads(data)
    except (OSError, ValueError, http.client.HTTPException, RecursionError):
        raise ProviderError("Provider transport or JSON failure") from None
    finally:
        conn.close()


def _number(raw):
    if type(raw) is int:
        return raw if 0 <= raw < 10**12 else None
    if isinstance(raw, str) and re.fullmatch(r"[0-9]{1,12}", raw):
        return int(raw)
    return None


def _id(raw):
    if type(raw) is int:
        raw = str(raw)
    return raw if isinstance(raw, str) and _SAFE_ID.fullmatch(raw) else None


def _identity(row, movie):
    """Do not synthesize provider IDs from the requested movie."""
    if not isinstance(row, dict):
        return None
    kind = row.get("type")
    if kind is not None and str(kind).casefold() not in {"movie", "film"}:
        return None
    tmdb_raw = row.get("tmdb_id", row.get("tmdbId"))
    imdb_raw = row.get("imdb_id", row.get("imdbId", row.get("imdb")))
    tmdb = _number(tmdb_raw)
    imdb = imdb_raw if isinstance(imdb_raw, str) and re.fullmatch(r"tt[0-9]{7,}", imdb_raw) else None
    if tmdb_raw not in (None, "") and not tmdb:
        return None
    if imdb_raw not in (None, "") and not imdb:
        return None
    year_raw = row.get("year", row.get("releaseYear"))
    year = _number(year_raw)
    if year_raw not in (None, "") and (year is None or not 1880 <= year <= 2099):
        return None
    try:
        identity = MovieIdentity(str(row.get("name") or row.get("title") or movie.title)[:300], year, tmdb, imdb)
    except ValueError:
        return None
    return identity if movie.matches(identity) else None


def _rows(payload, keys):
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        if payload.get("success") is False or payload.get("status") is False:
            raise ProviderError("Provider rejected search")
        for key in keys:
            if isinstance(payload.get(key), list):
                return payload[key]
    raise ProviderError("Unexpected provider response")


def _candidate(row, identity, subtitle_id):
    raw = row.get("lang") or row.get("language") or row.get("language_code")
    if not normalize_language(raw) or not subtitle_id:
        return None
    release = row.get("release_name") or row.get("releaseInfo") or row.get("releaseName") or row.get("name") or ""
    if isinstance(release, list):
        release = " / ".join(x for x in release if isinstance(x, str))
    if not isinstance(release, str):
        release = ""
    return SubtitleCandidate(identity, raw, subtitle_id, " ".join(release.split())[:300],
                             _number(row.get("downloads", row.get("downloadCount"))) or 0,
                             row.get("hi") is True or row.get("hearingImpaired") is True)


class _MetadataProvider(SubtitleProvider):
    env_key = ""
    host = ""

    def __init__(self, api_key=None, transport=request_json, download_transport=request_bytes):
        self._key = (os.environ.get(self.env_key, "") if api_key is None else api_key).strip()
        self._transport = transport
        self._download_transport = download_transport

    def configured(self):
        return bool(self._key)

    def _request(self, path, params, header_auth):
        if not self.configured():
            raise ProviderConfigError("Provider not configured")
        params = dict(params)
        headers = {"Accept": "application/json"}
        if header_auth:
            headers["X-API-Key"] = self._key
        else:
            params["api_key"] = self._key
        return self._transport(self.host, path, params, headers)

    def download(self, candidate):
        raise ProviderError("No download implementation")

    def _download(self, candidate, url, host, key=""):
        if not self.configured():
            raise ProviderConfigError("Provider not configured")
        try:
            raw = self._download_transport(url, host, key)
        except ProviderError as exc:
            logging.getLogger(__name__).warning("Subtitle source %s transfer rejected: %s", self.key, safe_failure_detail(exc))
            raise
        try:
            return validate_payload(raw, candidate.language)
        except ProviderError as exc:
            logging.getLogger(__name__).warning("Subtitle source %s payload rejected: %s", self.key, safe_failure_detail(exc))
            raise


class SubdlProvider(_MetadataProvider):
    key = "subdl"
    env_key = "SUBDL_API_KEY"
    host = "api.subdl.com"

    def download(self, candidate):
        if not isinstance(candidate, SubtitleCandidate) or not _SUBDL_PATH.fullmatch(candidate.subtitle_id):
            raise ProviderError("Invalid Subdl candidate")
        return self._download(candidate, "https://dl.subdl.com" + candidate.subtitle_id, "dl.subdl.com")

    def _search_once(self, movie, params):
        data = self._request("/api/v1/subtitles", params, False)
        if not isinstance(data, dict) or data.get("status") is not True:
            # The service can report a title miss as HTTP 200/status=false.
            if isinstance(data, dict) and data.get("status") is False and data.get("error") == "can\'t find movie or tv":
                return [], False
            raise ProviderError("Subdl rejected search")
        results, rows = data.get("results"), data.get("subtitles")
        if not isinstance(results, list) or not isinstance(rows, list):
            raise ProviderError("Invalid Subdl response")
        if not results:
            if rows:
                raise ProviderError("Subdl subtitles lack movie identity")
            return [], False
        # Official v1 response associates subtitles with the FIRST result only.
        identity = _identity(results[0], movie)
        if identity is None:
            logging.getLogger(__name__).warning("Subdl rejected first result: movie_identity")
            raise ProviderError("Subdl movie identity mismatch")
        first_id = _id(results[0].get("subdl_id")) or _id(results[0].get("sd_id"))
        output = []
        rejected = Counter()
        for row in rows:
            if not isinstance(row, dict):
                rejected["invalid_row"] += 1
                continue
            # sd_id on a subtitle row identifies that subtitle, not its movie.
            # The documented title ID field is subdl_id; the response already
            # associates the subtitle array with the verified first result.
            if row.get("subdl_id") not in (None, "", 0, "0") and _id(row["subdl_id"]) != first_id:
                rejected["movie_id"] += 1
                continue
            if any(row.get(k) not in (None, "", 0, "0") for k in ("season", "episode", "episode_from", "episode_end")) or row.get("full_season") is True:
                rejected["episode"] += 1
                continue
            # Prefer documented direct SRT file entries when their language
            # and movie/episode scope match. Otherwise use the parent ZIP.
            path = row.get("url")
            candidate = _candidate(row, identity, path) if isinstance(path, str) and _SUBDL_PATH.fullmatch(path) else None
            files = row.get("unpack_files")
            direct = []
            if isinstance(files, list):
                for file in files[:64]:
                    if not isinstance(file, dict) or str(file.get("format", "")).lower() != "srt":
                        continue
                    if any(file.get(k) not in (None, "", 0, "0") for k in ("season","episode")):
                        continue
                    target = file.get("url")
                    if not isinstance(target, str) or not _SUBDL_PATH.fullmatch(target) or target.endswith(".zip"):
                        continue
                    item = _candidate(file, identity, target)
                    if item and (candidate is None or normalize_language(item.language).code == normalize_language(candidate.language).code):
                        direct.append(item)
            if direct:
                output.extend(direct)
            elif candidate:
                output.append(candidate)
            else:
                rejected["path_or_language"] += 1
        logging.getLogger(__name__).info("Subdl rows=%d accepted=%d rejected_invalid=%d rejected_movie=%d rejected_episode=%d rejected_path_or_language=%d",
            len(rows), len(output), rejected["invalid_row"], rejected["movie_id"], rejected["episode"], rejected["path_or_language"])
        return output, len(rows) >= SUBDL_LIMIT

    def search(self, movie):
        params = {"type": "movie", "subs_per_page": SUBDL_LIMIT, "unpack": 1}
        if movie.tmdb_id:
            params["tmdb_id"] = movie.tmdb_id
        else:
            params["imdb_id"] = movie.imdb_id
        candidates, partial = {}, False

        def collect(languages):
            query = dict(params)
            if languages:
                query["languages"] = languages
            rows, capped = self._search_once(movie, query)
            for item in rows:
                key = (item.subtitle_id, normalize_language(item.language).code)
                candidates.setdefault(key, item)
            return capped

        # Documented comma-separated filter: one priority-language request
        # plus one unfiltered request in the common uncapped case. If the
        # grouped result is full or fails, inspect each language separately.
        # Never treat a capped response as proof that other languages are absent.
        grouped = ",".join(code.upper() for code in LANGUAGE_PRIORITY)
        try:
            split = collect(grouped)
            partial = split
        except (ProviderRateLimitError, ProviderAuthError):
            raise
        except ProviderError:
            split = True
            partial = True
        queries = [code.upper() for code in LANGUAGE_PRIORITY] if split else []
        queries.append(None)
        for languages in queries:
            try:
                capped = collect(languages)
                partial = partial or capped
            except (ProviderRateLimitError, ProviderAuthError):
                if not candidates:
                    raise
                partial = True
                break
            except ProviderError:
                partial = True
        return ProviderBatch(tuple(candidates.values()), partial)


class SubSourceProvider(_MetadataProvider):
    key = "subsource"
    env_key = "SUBSOURCE_API_KEY"
    host = "api.subsource.net"

    def download(self, candidate):
        if not isinstance(candidate, SubtitleCandidate) or not _id(candidate.subtitle_id):
            raise ProviderError("Invalid SubSource candidate")
        url = f"https://api.subsource.net/api/v1/subtitles/{candidate.subtitle_id}/download"
        return self._download(candidate, url, self.host, self._key)

    def search(self, movie):
        params = {"searchType": "imdb", "imdb": movie.imdb_id} if movie.imdb_id else {
            "searchType": "text", "q": movie.title,
        }
        if movie.year is not None and not movie.imdb_id:
            params["year"] = movie.year
        data = self._request("/api/v1/movies/search", params, True)
        matches = {}
        rows = _rows(data, ("data", "results", "movies", "found"))
        for row in rows:
            if not isinstance(row, dict):
                continue
            if any(row.get(k) not in (None, "", 0, "0") for k in ("season", "seasonNumber", "episode", "episodeNumber")):
                continue
            identity = _identity(row, movie)
            # Some IMDb-scoped search rows carry title/year/movieId but
            # omit external IDs. Only accept an exact title AND year in
            # that scope; never override a conflicting explicit ID.
            explicit = ("tmdb_id", "tmdbId", "imdb_id", "imdbId", "imdb")
            if (identity is None and movie.imdb_id and movie.year is not None
                    and all(row.get(k) in (None, "") for k in explicit)
                    and str(row.get("type", "movie")).casefold() in {"movie", "film"}
                    and _number(row.get("releaseYear", row.get("year"))) == movie.year
                    and any(_title_key(row.get(k)) == _title_key(movie.title)
                            for k in ("title", "alternateTitle", "name"))):
                identity = movie
            if identity is None:
                continue
            movie_id = _id(row.get("movieId") or row.get("id") or row.get("_id"))
            if movie_id:
                matches[movie_id] = identity
        if not matches:
            return ProviderBatch((), False)
        if len(matches) != 1:
            raise ProviderError("Ambiguous SubSource movie identity")
        movie_id, identity = next(iter(matches.items()))
        output, seen = [], set()
        for page in range(1, MAX_PAGES + 1):
            try:
                data = self._request("/api/v1/subtitles", {"movieId": movie_id, "page": page, "limit": 100}, True)
                rows = _rows(data, ("data", "subtitles", "results"))
            except ProviderError:
                if not output:
                    raise
                return ProviderBatch(tuple(output), True)
            new = 0
            for row in rows:
                if not isinstance(row, dict):
                    continue
                if row.get("movieId") is not None and _id(row["movieId"]) != movie_id:
                    continue
                sub_id = _id(row.get("subtitleId") or row.get("id") or row.get("_id"))
                if sub_id in seen or not sub_id:
                    continue
                seen.add(sub_id)
                new += 1
                candidate = _candidate(row, identity, sub_id)
                if candidate:
                    output.append(candidate)
            meta = data.get("pagination", data) if isinstance(data, dict) else {}
            if not isinstance(meta, dict):
                return ProviderBatch(tuple(output), True)
            total = _number(meta.get("totalPages", meta.get("total_pages")))
            if total is not None:
                if total == 0 and rows or total < page and rows:
                    return ProviderBatch(tuple(output), True)
                if page >= total:
                    return ProviderBatch(tuple(output), False)
            elif not rows:
                return ProviderBatch(tuple(output), False)
            else:
                # Pagination schema not verified live: retain candidates and
                # avoid claiming completeness on unpaginated/unknown payloads.
                return ProviderBatch(tuple(output), True)
            if not rows or not new:
                return ProviderBatch(tuple(output), True)
        return ProviderBatch(tuple(output), True)


def _title_key(value):
    if not isinstance(value, str):
        return ""
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


class WyzieProvider(_MetadataProvider):
    """Ready-made SRT metadata from the documented /search ID endpoint.

    Wyzie's response does not always echo a movie ID. Its ID-scoped request
    binds results to a canonical movie; require matching media title too.
    If explicit identity fields exist, reject contradictions.
    Signed download URLs are intentionally not persisted or returned.
    The secure-download stage must revalidate the selected source and ID.
    """
    key = "wyzie"
    env_key = "WYZIE_API_KEY"
    host = "sub.wyzie.io"

    def __init__(self, api_key=None, transport=request_json, all_sources=None, download_transport=request_bytes):
        super().__init__(api_key, transport, download_transport)
        self._all_sources = (os.environ.get("WYZIE_ALL_SOURCES", "0") == "1"
                             if all_sources is None else all_sources is True)

    def _fetch_rows(self, movie):
        if not self.configured():
            raise ProviderConfigError("Provider not configured")
        params = {"id": movie.imdb_id or str(movie.tmdb_id),
                  "format": "srt", "key": self._key}
        # No language or limit parameter: return all languages in one search.
        # "all" can charge one request per upstream source; explicitly opt in.
        if self._all_sources:
            params["source"] = "all"
        rows = self._transport(self.host, "/search", params, {"Accept": "application/json"})
        if not isinstance(rows, list):
            raise ProviderError("Invalid Wyzie response")
        return rows

    def search(self, movie):
        return self._parse_rows(movie, self._fetch_rows(movie))

    def _parse_rows(self, movie, rows):
        candidates = {}
        partial = False
        for row in rows:
            if not isinstance(row, dict):
                partial = True
                continue
            # Do not request Wyzie translation/fix endpoints or AI subtitles.
            if row.get("ai") is True:
                continue
            if "ai" in row and row["ai"] is not False:
                partial = True
                continue
            if str(row.get("format", "")).lower() != "srt":
                partial = True
                continue
            if _title_key(row.get("media")) != _title_key(movie.title) or not _title_key(movie.title):
                partial = True
                continue
            identity_fields = ("tmdb_id", "tmdbId", "imdb_id", "imdbId", "imdb")
            if any(row.get(k) not in (None, "") for k in identity_fields):
                identity = _identity(row, movie)
                if identity is None:
                    partial = True
                    continue
            else:
                identity = movie
            year = row.get("year", row.get("releaseYear"))
            if year not in (None, "") and (_number(year) is None or
                    (movie.year is not None and _number(year) != movie.year)):
                partial = True
                continue
            if row.get("type") not in (None, "movie", "film") or any(
                row.get(k) not in (None, "", 0) for k in ("season", "episode")
            ):
                partial = True
                continue
            upstream = _id(row.get("source"))
            sub_id = _id(row.get("id"))
            raw = row.get("language") or row.get("display")
            lang = normalize_language(raw)
            if not upstream or not sub_id or not lang:
                partial = True
                continue
            release = next((value for value in (row.get("release"), row.get("fileName"))
                            if isinstance(value, str) and value.strip()), "")
            if not release and isinstance(row.get("releases"), list):
                release = next((r for r in row["releases"] if isinstance(r, str) and r.strip()), "")
            key = upstream + ":" + sub_id
            candidate = SubtitleCandidate(identity, raw, key, " ".join(release.split())[:300],
                                          _number(row.get("downloadCount")) or 0,
                                          row.get("isHearingImpaired") is True, upstream)
            if key in candidates and normalize_language(candidates[key].language).code != lang.code:
                raise ProviderError("Conflicting Wyzie subtitle identity")
            candidates.setdefault(key, candidate)
        return ProviderBatch(tuple(candidates.values()), partial)


    def download(self, candidate):
        if not isinstance(candidate, SubtitleCandidate) or not candidate.upstream_source:
            raise ProviderError("Invalid Wyzie candidate")
        # Re-query rather than persisting a signed URL in a candidate/cache.
        rows = self._fetch_rows(candidate.movie)
        validated = self._parse_rows(candidate.movie, rows)
        def same(item):
            return (item.subtitle_id == candidate.subtitle_id and item.upstream_source == candidate.upstream_source
                    and candidate.movie.matches(item.movie) and normalize_language(item.language).code == normalize_language(candidate.language).code)
        if not any(same(item) for item in validated.candidates):
            raise ProviderError("Wyzie candidate no longer verified")
        urls = set()
        for row in rows:
            if not isinstance(row, dict):
                continue
            one = self._parse_rows(candidate.movie, [row])
            if any(same(item) for item in one.candidates):
                url = row.get("url")
                if isinstance(url, str):
                    urls.add(url)
        if len(urls) != 1:
            raise ProviderError("Ambiguous Wyzie download")
        url = urls.pop()
        from subtitle_download import _target
        path, params = _target(url, self.host)
        allowed_ids = {str(x) for x in (candidate.movie.tmdb_id, candidate.movie.imdb_id) if x is not None}
        if "id" in params and params["id"] not in allowed_ids:
            raise ProviderError("Wyzie movie identity mismatch")
        if "lang" in params and normalize_language(params["lang"]).code != normalize_language(candidate.language).code:
            raise ProviderError("Wyzie download language mismatch")
        if path.rsplit("/", 1)[-1] != candidate.subtitle_id.split(":", 1)[-1]:
            raise ProviderError("Wyzie download identity mismatch")
        return self._download(candidate, url, self.host, self._key)


def build_provider_registry():
    """Instantiate configured providers only when the new search path runs.

    Future direct OpenSubtitles or Podnapisi adapters should implement
    SubtitleProvider and be appended here after credentialed compatibility
    and secure-download tests. No placeholder sends network requests.
    """
    return ProviderRegistry((SubdlProvider(), SubSourceProvider(), WyzieProvider()))
