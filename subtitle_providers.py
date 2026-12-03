"""Metadata-only adapters for Subdl v1 and SubSource v1.

The download method is intentionally disabled until the secure subtitle
validation stage. Never connect these adapters to Telegram before that stage.
"""
import http.client
import json
import os
import re
import ssl
from urllib.parse import urlencode

from providers import (
    LANGUAGE_PRIORITY, MovieIdentity, ProviderAuthError, ProviderBatch,
    ProviderConfigError, ProviderError, ProviderRateLimitError,
    SubtitleCandidate, SubtitleProvider, normalize_language,
)

MAX_JSON = 4 * 1024 * 1024
MAX_PAGES = 5
SUBDL_LIMIT = 30
HOSTS = {"api.subdl.com", "api.subsource.net"}
_SAFE_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_SUBDL_PATH = re.compile(r"/subtitle/[A-Za-z0-9_-]{1,128}\.zip")


def request_json(host, path, params, headers):
    if host not in HOSTS or not re.fullmatch(r"/api/v1/(?:subtitles|movies/search)", path):
        raise ProviderError("Unapproved API endpoint")
    conn = http.client.HTTPSConnection(host, timeout=10, context=ssl.create_default_context())
    try:
        conn.request("GET", path + "?" + urlencode(params), headers=headers)
        res = conn.getresponse()
        if res.status in (401, 403):
            raise ProviderAuthError("Provider authorization failed")
        if res.status == 429:
            raise ProviderRateLimitError("Provider rate limit")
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
    raw = row.get("lang") or row.get("language")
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

    def __init__(self, api_key=None, transport=request_json):
        self._key = (os.environ.get(self.env_key, "") if api_key is None else api_key).strip()
        self._transport = transport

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
        raise ProviderError("Secure download stage not enabled")


class SubdlProvider(_MetadataProvider):
    key = "subdl"
    env_key = "SUBDL_API_KEY"
    host = "api.subdl.com"

    def _search_once(self, movie, params):
        data = self._request("/api/v1/subtitles", params, False)
        if not isinstance(data, dict) or data.get("status") is not True:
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
            raise ProviderError("Subdl movie identity mismatch")
        first_id = _id(results[0].get("sd_id"))
        output = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            if row.get("sd_id") is not None and _id(row["sd_id"]) != first_id:
                continue
            # Never retain arbitrary download URLs or credentials.
            path = row.get("url")
            if not isinstance(path, str) or not _SUBDL_PATH.fullmatch(path):
                continue
            candidate = _candidate(row, identity, path)
            if candidate:
                output.append(candidate)
        return output, len(rows) >= SUBDL_LIMIT

    def search(self, movie):
        params = {"type": "movie", "subs_per_page": SUBDL_LIMIT}
        if movie.tmdb_id:
            params["tmdb_id"] = movie.tmdb_id
        else:
            params["imdb_id"] = movie.imdb_id
        candidates, partial = {}, False
        # Separate top-language requests avoid a popular language consuming all
        # 30 slots. The unfiltered request also discovers other languages.
        # v1 has a documented result limit, not a reliable continuation cursor.
        for language in (*LANGUAGE_PRIORITY, None):
            query = dict(params)
            if language:
                query["languages"] = language.upper()
            try:
                rows, capped = self._search_once(movie, query)
            except (ProviderRateLimitError, ProviderAuthError):
                if not candidates:
                    raise
                partial = True
                break
            except ProviderError:
                partial = True
                continue
            partial = partial or capped
            for item in rows:
                key = (item.subtitle_id, normalize_language(item.language).code)
                candidates.setdefault(key, item)
        return ProviderBatch(tuple(candidates.values()), partial)


class SubSourceProvider(_MetadataProvider):
    key = "subsource"
    env_key = "SUBSOURCE_API_KEY"
    host = "api.subsource.net"

    def search(self, movie):
        params = {"searchType": "imdb", "imdb": movie.imdb_id} if movie.imdb_id else {
            "searchType": "text", "q": movie.title,
        }
        if movie.year is not None and not movie.imdb_id:
            params["year"] = movie.year
        data = self._request("/api/v1/movies/search", params, True)
        matches = {}
        for row in _rows(data, ("data", "results", "movies", "found")):
            identity = _identity(row, movie)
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
                data = self._request("/api/v1/subtitles", {"movieId": movie_id, "page": page}, True)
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
