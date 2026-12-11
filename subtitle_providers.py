"""Search and validated downloads for Subdl, SubSource and Wyzie.

These adapters remain isolated from the running Telegram bot.
"""
import http.client
import json
import logging
import os
import re
import ssl
import socket
from dataclasses import replace
import unicodedata
from urllib.parse import urlencode, urlsplit, parse_qsl, quote, unquote
from subtitle_download import request_bytes, validate_payload, _PATHS, safe_failure_detail, podnapisi_tls_context, _podnapisi_dh_error, MAX_DOWNLOAD
from cloudflare_core import RelaySettings, RelayFailure, podnapisi_search
from runtime_safety import runtime_events
from collections import Counter
from threading import Lock
from time import monotonic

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
    ("www.podnapisi.net", "/subtitles/search/advanced"),
}
_SAFE_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_SUBDL_PATH = _PATHS["dl.subdl.com"]


class _RecoverableMetadataTransport(ProviderError):
    def __init__(self, message, code):
        super().__init__(message)
        self.code = code


def request_json(host, path, params, headers):
    started = monotonic()
    is_podnapisi = (host, path) == ("www.podnapisi.net", "/subtitles/search/advanced")
    try:
        result = _request_json(host, path, params, headers)
    except _RecoverableMetadataTransport as direct_error:
        if not is_podnapisi:
            raise
        runtime_events.record("podnapisi", "direct_search", "failed",
                              detail=direct_error.code, elapsed=monotonic()-started)
        settings = RelaySettings.from_env()
        if not settings.usable():
            runtime_events.record("podnapisi", "relay", "blocked", detail="relay_disabled" if settings.state == "disabled" else "relay_invalid")
            raise
        log = logging.getLogger(__name__)
        log.info("Podnapisi direct transport failed: %s elapsed=%.2fs",
                 direct_error.code, monotonic() - started)
        relay_started = monotonic()
        try:
            result = podnapisi_search(settings, params)
        except RelayFailure as failure:
            elapsed = monotonic() - relay_started
            direct_error.relay_detail = failure.detail
            direct_error.relay_worker_detail = failure.worker_detail
            log.warning("Podnapisi relay failed: %s elapsed=%.2fs", failure.detail, elapsed)
            runtime_events.record("podnapisi", "relay", "failed", detail=failure.detail, elapsed=elapsed)
            if failure.worker_detail:
                log.warning("Podnapisi relay reported: %s", failure.worker_detail)
                runtime_events.record("podnapisi", "relay_worker", "failed", detail=failure.worker_detail)
        else:
            elapsed = monotonic() - relay_started
            log.info("Podnapisi relay response: elapsed=%.2fs", elapsed)
            runtime_events.record("podnapisi", "relay", "ok", elapsed=elapsed)
            return result
        # Preserve the original provider failure, not relay credentials or body.
        raise direct_error from None
    except ProviderError as error:
        if is_podnapisi:
            runtime_events.record("podnapisi", "direct_search", "failed",
                                  detail=safe_failure_detail(error), elapsed=monotonic()-started)
        raise
    else:
        if is_podnapisi:
            # Transport/JSON success only, not validation of film identity.
            runtime_events.record("podnapisi", "direct_search", "ok",
                                  elapsed=monotonic()-started)
        return result


def _request_json(host, path, params, headers, *, secure_dh_retry=False):
    if (host, path) not in API_ENDPOINTS and not (host == _SUBTIS_HOST and not params and _subtis_api_path(path)):
        raise ProviderError("Unapproved API endpoint")
    context = podnapisi_tls_context() if secure_dh_retry and host == "www.podnapisi.net" else ssl.create_default_context()
    conn = http.client.HTTPSConnection(host, timeout=10, context=context)
    try:
        conn.request("GET", path + "?" + urlencode(params), headers=headers)
        res = conn.getresponse()
        logging.getLogger(__name__).info("Subtitle API %s HTTP %d", host, res.status)
        if res.status in (401, 403):
            raise ProviderAuthError("Provider authorization failed", http_status=res.status)
        if res.status in (402, 429):
            raise ProviderRateLimitError("Provider rate limit", http_status=res.status)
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
            raise ProviderError("Provider HTTP failure", http_status=res.status)
        data = res.read(MAX_JSON + 1)
        if len(data) > MAX_JSON:
            raise ProviderError("Provider response too large")
        return json.loads(data)
    except ssl.SSLError as exc:
        if not secure_dh_retry and _podnapisi_dh_error(exc, host):
            conn.close()
            logging.getLogger(__name__).info("Podnapisi TLS retry without finite-field DH")
            return _request_json(host, path, params, headers, secure_dh_retry=True)
        logging.getLogger(__name__).warning("Subtitle API %s TLS validation or handshake failed", host)
        raise ProviderError("Provider TLS failure") from None
    except socket.gaierror:
        if not secure_dh_retry and host == "www.podnapisi.net":
            raise _RecoverableMetadataTransport("Provider DNS failure", "dns") from None
        raise ProviderError("Provider DNS failure") from None
    except json.JSONDecodeError:
        raise ProviderError("Provider invalid JSON") from None
    except TimeoutError:
        if not secure_dh_retry and host == "www.podnapisi.net":
            raise _RecoverableMetadataTransport("Provider timeout", "timeout") from None
        raise ProviderError("Provider timeout") from None
    except (OSError, http.client.HTTPException):
        if not secure_dh_retry and host == "www.podnapisi.net":
            raise _RecoverableMetadataTransport("Provider transport or JSON failure", "transport") from None
        raise ProviderError("Provider transport or JSON failure") from None
    except (ValueError, RecursionError):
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


def _subdl_link(raw):
    """Strip a documented api_key query before retaining a verified path."""
    if not isinstance(raw, str) or len(raw) > 8192 or any(ord(c) < 33 or ord(c) == 127 for c in raw) or "\\" in raw:
        return None, False
    if raw.startswith("subtitle/"):
        raw = "/" + raw
    try:
        u = urlsplit(raw)
        if (u.scheme or u.netloc) and (u.scheme != "https" or u.netloc != "dl.subdl.com"):
            return None, False
        if u.fragment or not _SUBDL_PATH.fullmatch(u.path):
            return None, False
        # An empty query has no parameters on every supported Python version.
        # Python 3.10 strict parse_qsl otherwise rejects a valid unsigned link.
        params = (parse_qsl(u.query, keep_blank_values=True, strict_parsing=True,
                            max_num_fields=1) if u.query else [])
        if u.query and (len(params) != 1 or params[0][0] != "api_key" or not params[0][1] or len(params[0][1]) > 4096):
            return None, False
        return u.path, bool(params)
    except (ValueError, TypeError):
        return None, False


def _subdl_path(raw):
    return _subdl_link(raw)[0]


def _subdl_language(row):
    # The provider exposes both a display label (lang) and a language code
    # (language); prefer a recognized code, never accept conflicting codes.
    known = [(raw, normalize_language(raw)) for raw in
             (row.get("language"), row.get("lang"), row.get("language_code"))]
    valid = [(raw, lang) for raw, lang in known if lang]
    if not valid or len({lang.code for _, lang in valid}) != 1:
        return None
    return valid[0][0]


def _subdl_episode_fields(row):
    return tuple(row.get(k) for k in ("season","episode","episode_from","episode_end","episode_to"))


def _subdl_default_episode_fields(row):
    return all(v in (None, "", 0, "0", 1, "1") for v in _subdl_episode_fields(row))


_SUBDL_EPISODE_MARKER = re.compile(r"(?i)(?:\bs\d{1,3}[ ._-]*e\d{1,4}\b|\b\d{1,3}x\d{1,4}\b|\b(?:episode|season|ep)[ ._-]*\d+|\bseason[ ._-]*pack\b)")

def _explicit_episode_release(value):
    """Only reject extra episodic evidence when the filename is release-like.

    GuessIt is supplementary; it cannot override verified movie identity,
    infer an IMDb ID, or make an ordinary title into an episode by itself.
    """
    if not isinstance(value, str):
        return False
    if _SUBDL_EPISODE_MARKER.search(value):
        return True
    if not 1 <= len(value) <= 300:
        return False
    # Explicit season/episode token, including underscore-separated releases.
    # Avoid interpreting standalone numbers in movie titles as episode numbers.
    if not re.search(r"(?i)(?:^|[ ._-])(?:s\d{1,3}(?:e\d{1,4})?|e\d{1,4})(?:$|[ ._-])", value):
        return False
    if not re.search(r"(?i)(?:\.(?:srt|vtt|ass|ssa|mkv|mp4)$|(?:^|[ ._-])(?:720p|1080p|2160p|webrip|web-dl|bluray)(?:$|[ ._-]))", value):
        return False
    try:
        from guessit import guessit
        parsed = guessit(value)
        return parsed.get("type") == "episode" and any(
            parsed.get(key) is not None for key in ("season", "episode"))
    except Exception:
        # No new rejection on parser failure; retain the original guard.
        return False


def _subdl_episode_name(row):
    return any(_explicit_episode_release(v) for v in
               (row.get("name"),row.get("release_name")))


class SubdlProvider(_MetadataProvider):
    key = "subdl"
    env_key = "SUBDL_API_KEY"
    host = "api.subdl.com"

    def download(self, candidate):
        if not isinstance(candidate, SubtitleCandidate) or not _SUBDL_PATH.fullmatch(candidate.subtitle_id):
            raise ProviderError("Invalid Subdl candidate")
        return self._download(candidate, "https://dl.subdl.com" + candidate.subtitle_id, "dl.subdl.com",
                              self._key if candidate.authenticated_download is True else "")

    def _search_once(self, movie, params, diagnostics=None):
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
            if (row.get("full_season") not in (None,False,0,"0","")
                    or row.get("ai_translated") not in (None,False,0,"0","")
                    or _number(row.get("production_type")) == 3):
                rejected["episode_or_ai"] += 1
                continue
            # Positive season/episode values can be uploader defaults for a
            # movie (official upload example uses 1/1). Recover only a single
            # explicit SRT under a verified movie, never a pack or episode range.
            episode_metadata = any(v not in (None,"",0,"0") for v in _subdl_episode_fields(row))
            if _subdl_episode_name(row) or not _subdl_default_episode_fields(row):
                rejected["episode"] += 1
                continue
            path, signed = _subdl_link(row.get("url"))
            parent_lang = _subdl_language(row)
            parent_has_language = any(row.get(k) not in (None,"") for k in ("language","lang","language_code"))
            if parent_has_language and parent_lang is None:
                rejected["language"] += 1
                continue
            candidate = _candidate(dict(row, lang=parent_lang), identity, path) if path and parent_lang else None
            if candidate and signed:
                candidate = replace(candidate, authenticated_download=True)
            files = row.get("unpack_files")
            direct = []
            if isinstance(files,list) and len(files) <= 64:
                for file in files:
                    if not isinstance(file,dict) or str(file.get("format","")).lower() != "srt":
                        continue
                    if file.get("full_season") not in (None,False,0,"0","") or file.get("ai_translated") not in (None,False,0,"0",""):
                        continue
                    if _subdl_episode_name(file) or not _subdl_default_episode_fields(file):
                        continue
                    child_episode = any(v not in (None,"",0,"0") for v in _subdl_episode_fields(file))
                    if episode_metadata or child_episode:
                        if (len(files) != 1 or str(results[0].get("type","")).casefold() != "movie"
                                or not isinstance(file.get("name"),str) or not file["name"].lower().endswith(".srt")):
                            continue
                    target, child_signed = _subdl_link(file.get("url"))
                    if not target or target.endswith(".zip"):
                        continue
                    fid = file.get("file_n_id")
                    if fid not in (None,"") and (_id(fid) is None or target.rsplit("/",1)[-1] != str(fid)):
                        continue
                    child_lang = _subdl_language(file)
                    if child_lang is None and not any(file.get(k) not in (None,"") for k in ("language","lang","language_code")):
                        child_lang = parent_lang
                    if not child_lang or (parent_lang and normalize_language(child_lang).code != normalize_language(parent_lang).code):
                        continue
                    item = _candidate(dict(file, lang=child_lang), identity, target)
                    if item:
                        direct.append(replace(item, authenticated_download=True) if child_signed else item)
            if direct:
                output.extend(direct)
            elif candidate and not episode_metadata:
                output.append(candidate)
            elif episode_metadata:
                rejected["episode"] += 1
            else:
                rejected["path_or_language"] += 1
                if not path:
                    rejected["path"] += 1
                if not parent_lang:
                    rejected["missing_language"] += 1
        logging.getLogger(__name__).info("Subdl rows=%d accepted=%d rejected_invalid=%d rejected_movie=%d rejected_episode=%d rejected_path_or_language=%d rejected_language=%d rejected_pack_or_ai=%d rejected_path=%d missing_language=%d",
            len(rows), len(output), rejected["invalid_row"], rejected["movie_id"], rejected["episode"], rejected["path_or_language"], rejected["language"], rejected["episode_or_ai"], rejected["path"], rejected["missing_language"])
        if diagnostics is not None:
            diagnostics.update(rows=len(rows), accepted=len(output), rejected_path=rejected["path"],
                               rejected_episode=rejected["episode"] + rejected["episode_or_ai"],
                               rejected_language=rejected["language"] + rejected["missing_language"])
        return output, len(rows) >= SUBDL_LIMIT

    def search(self, movie):
        params = {"type": "movie", "subs_per_page": SUBDL_LIMIT, "unpack": 1}
        if movie.tmdb_id:
            params["tmdb_id"] = movie.tmdb_id
        else:
            params["imdb_id"] = movie.imdb_id
        candidates, partial = {}, False
        completed = 0
        quota_or_auth = False
        diagnostics = Counter()

        def collect(languages):
            nonlocal completed
            query = dict(params)
            if languages:
                query["languages"] = languages
            rows, capped = self._search_once(movie, query, diagnostics)
            completed += 1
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
                quota_or_auth = True
                break
            except ProviderError:
                partial = True
        # Search a second verified identifier only if the initial search
        # found no usable files; never relax movie identity or quota guards.
        if not candidates and completed and not quota_or_auth and movie.tmdb_id and movie.imdb_id:
            params.pop("tmdb_id", None)
            params["imdb_id"] = movie.imdb_id
            logging.getLogger(__name__).info("Subdl alternate verified identifier search")
            for languages in (grouped, None):
                try:
                    partial = collect(languages) or partial
                except (ProviderRateLimitError, ProviderAuthError):
                    if not candidates:
                        raise
                    partial = True
                    break
                except ProviderError:
                    partial = True
        detail = " ".join(f"{k}={diagnostics[k]}" for k in ("rows", "accepted", "rejected_path", "rejected_episode", "rejected_language"))
        return ProviderBatch(tuple(candidates.values()), partial, detail)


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

        def collect_rows(rows, expected_language=None):
            new = 0
            for row in rows:
                if not isinstance(row, dict):
                    continue
                if row.get("movieId") is not None and _id(row["movieId"]) != movie_id:
                    continue
                if any(row.get(k) not in (None, "", False, 0, "0")
                       for k in ("forced", "isForced", "ai_translated", "machine_translated",
                                 "seasonNumber", "episodeNumber")):
                    continue
                sub_id = _id(row.get("subtitleId") or row.get("id") or row.get("_id"))
                if not sub_id or sub_id in seen:
                    continue
                candidate = _candidate(row, identity, sub_id)
                if candidate is None:
                    continue
                if expected_language is not None and normalize_language(candidate.language).code != expected_language:
                    continue
                seen.add(sub_id)
                output.append(candidate)
                new += 1
            return new

        def recover_priority_languages(codes):
            # Reference catalog documents one request per language with limit=100.
            # Keep the bounded recovery budget even if pagination is missing.
            for code in codes:
                language = normalize_language(code)
                if language is None:
                    continue
                try:
                    data = self._request("/api/v1/subtitles",
                        {"movieId": movie_id, "limit": 100, "language": language.name.lower()}, True)
                    collect_rows(_rows(data, ("data", "subtitles", "results")), code)
                except (ProviderAuthError, ProviderRateLimitError):
                    break
                except ProviderError:
                    continue

        for page in range(1, MAX_PAGES + 1):
            try:
                data = self._request("/api/v1/subtitles", {"movieId": movie_id, "page": page, "limit": 100}, True)
                rows = _rows(data, ("data", "subtitles", "results"))
            except ProviderError:
                if not output:
                    raise
                return ProviderBatch(tuple(output), True)
            new = collect_rows(rows)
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
                # A response without pagination can hide preferred languages
                # even below the requested cap. For a short response, only
                # probe languages ranked above its best validated candidate.
                # Do not spend extra calls when Arabic is already available.
                if len(rows) >= 100:
                    recover_priority_languages(LANGUAGE_PRIORITY)
                else:
                    best = min((normalize_language(item.language).priority
                                for item in output), default=len(LANGUAGE_PRIORITY))
                    recover_priority_languages(LANGUAGE_PRIORITY[:best])
                return ProviderBatch(tuple(output), True, "pagination_unknown")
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
            if _title_key(row.get("media")) not in {_title_key(x) for x in (movie.title,*movie.aliases) if _title_key(x)}:
                partial = True
                continue
            identity_fields = ("tmdb_id", "tmdbId", "imdb_id", "imdbId", "imdb")
            if any(row.get(k) not in (None, "") for k in identity_fields):
                identity = _identity(row, movie)
                if identity is None:
                    partial = True
                    continue
                identity = movie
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



# Direct subtitle search is independent of the local OPUS language corpus.
_OS_HOSTS = {"api.opensubtitles.com", "vip-api.opensubtitles.com"}
_OS_ENDPOINTS = {("POST", "/api/v1/login"), ("GET", "/api/v1/subtitles"),
                 ("POST", "/api/v1/download")}

def _canonical_os_redirect(location, host, path, params, previous_query):
    """Allow one canonical GET on the original trusted origin, preserving identity."""
    if not isinstance(location, str) or not location or len(location) > 4096 or any(ord(c) < 33 or ord(c) == 127 for c in location) or "\\" in location:
        return None
    try:
        u = urlsplit(location)
        if (u.scheme or u.netloc) and (u.scheme != "https" or u.netloc != host):
            return None
        if u.path != path or u.fragment or not u.query or u.query == previous_query:
            return None
        pairs = parse_qsl(u.query, strict_parsing=True, keep_blank_values=True, max_num_fields=12)
        new = dict(pairs)
        old = {k: str(v) for k,v in params.items()}
        if len(new) != len(pairs) or any(k not in old or old[k] != v for k,v in new.items()):
            return None
        removable = {"page": "1", "order_direction": "desc", "order_by": "download_count",
                     "machine_translated": "exclude"}
        if any(k not in new and removable.get(k) != v for k,v in old.items()):
            return None
        if not any(k in new for k in ("imdb_id", "tmdb_id")):
            return None
        return u.query
    except (ValueError, TypeError):
        return None


def request_opensubtitles(host, method, path, params, headers, payload=None, *, _redirect_query=None):
    if host not in _OS_HOSTS or (method, path) not in _OS_ENDPOINTS:
        raise ProviderError("Unapproved API endpoint")
    # OpenSubtitles canonical GET query strings require alphabetical keys
    # and form-encoded spaces (+). Sending the canonical request directly
    # avoids a 301 and an extra request. Only the same-origin canonical GET may retry.
    query = _redirect_query if _redirect_query is not None else (urlencode(sorted(params.items())) if params else "")
    conn = http.client.HTTPSConnection(host, timeout=15, context=ssl.create_default_context())
    try:
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        conn.request(method, path + ("?" + query if query else ""), body=body, headers=headers)
        res = conn.getresponse()
        logging.getLogger(__name__).info("Subtitle API %s HTTP %d endpoint=%s method=%s", host, res.status, path, method)
        if 300 <= res.status < 400:
            if (res.status in (301, 308) and method == "GET" and path == "/api/v1/subtitles"
                    and _redirect_query is None and any(k in params for k in ("imdb_id", "tmdb_id"))):
                canonical = _canonical_os_redirect(res.getheader("Location"), host, path, params, query)
                if canonical is not None:
                    conn.close()
                    return request_opensubtitles(host, method, path, params, headers, payload,
                                                 _redirect_query=canonical)
            # Never follow cross-origin, changed identity or POST redirects.
            raise ProviderError("OpenSubtitles unexpected redirect", http_status=res.status)
        if res.status in (401, 403):
            raise ProviderAuthError("Provider authorization failed", http_status=res.status)
        if res.status in (402, 406, 429):
            raise ProviderRateLimitError("Provider rate limit", http_status=res.status)
        if res.status != 200:
            raise ProviderError("Provider HTTP failure", http_status=res.status)
        raw = res.read(MAX_JSON + 1)
        if len(raw) > MAX_JSON:
            raise ProviderError("Provider response too large")
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ProviderError("Unexpected provider response")
        return data
    except (OSError, ValueError, http.client.HTTPException, RecursionError):
        raise ProviderError("Provider transport or JSON failure") from None
    finally:
        conn.close()


class OpenSubtitlesProvider(SubtitleProvider):
    key = "opensubtitles"

    def __init__(self, api_key=None, username=None, password=None,
                 transport=request_opensubtitles, download_transport=request_bytes):
        self._key = (os.getenv("OPENSUBTITLES_API_KEY", "") if api_key is None else api_key).strip()
        self._username = (os.getenv("OPENSUBTITLES_USERNAME", "") if username is None else username).strip()
        self._password = os.getenv("OPENSUBTITLES_PASSWORD", "") if password is None else password
        self._transport, self._download_transport = transport, download_transport
        self._host, self._token, self._expires = "api.opensubtitles.com", "", 0
        self._lock = Lock()
        self._enabled = os.getenv("OPENSUBTITLES_ENABLED", "1") == "1"

    def configured(self):
        return self._enabled and bool(self._key and self._username and self._password)

    def _headers(self):
        return {"Api-Key": self._key, "User-Agent": "Subot v1.0",
                "Accept": "application/json", "Content-Type": "application/json"}

    def _login(self):
        if not self.configured():
            raise ProviderConfigError("Provider not configured")
        with self._lock:
            if self._token and monotonic() < self._expires:
                return self._host, self._token
            result = self._transport("api.opensubtitles.com", "POST", "/api/v1/login",
                {}, self._headers(), {"username": self._username, "password": self._password})
            token, host = result.get("token"), result.get("base_url", "api.opensubtitles.com")
            if (not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9._~+/-]{1,8192}={0,2}", token)
                    or not isinstance(host,str) or host not in _OS_HOSTS):
                raise ProviderAuthError("Provider authorization failed")
            self._host, self._token, self._expires = host, token, monotonic() + 12*3600
            return host, token

    def _request(self, method, path, params, payload=None):
        for attempt in range(2):
            host, token = self._login()
            headers = self._headers()
            headers["Authorization"] = "Bearer " + token
            try:
                return self._transport(host, method, path, params, headers, payload)
            except ProviderAuthError:
                with self._lock:
                    if self._token == token:
                        self._token, self._expires = "", 0
                if attempt:
                    raise

    @staticmethod
    def _candidate(movie, row):
        a = row.get("attributes") if isinstance(row, dict) else None
        if not isinstance(a, dict) or any(a.get(k) not in (None,False,0,"0") for k in ("machine_translated","ai_translated","foreign_parts_only")):
            return []
        f = a.get("feature_details")
        if not isinstance(f, dict) or str(f.get("feature_type", "")).casefold() != "movie":
            return []
        if any(f.get(k) not in (None, "", 0, "0") for k in ("season_number","episode_number","parent_imdb_id","parent_tmdb_id")):
            return []
        imdb = f.get("imdb_id")
        if imdb not in (None, ""):
            if isinstance(imdb, str) and re.fullmatch(r"tt[0-9]{7,}", imdb):
                pass
            elif _number(imdb):
                imdb = "tt" + str(_number(imdb)).zfill(7)
            else:
                return []
        identity = _identity(dict(f, imdb_id=imdb, type="movie"), movie)
        lang = normalize_language(a.get("language"))
        files = a.get("files")
        if identity is None or not lang or not isinstance(files, list):
            return []
        # A multi-disc subtitle is not a complete movie file. Do not guess.
        if len(files) != 1 or not isinstance(files[0], dict):
            return []
        fid = _number(files[0].get("file_id"))
        if not fid:
            return []
        release = a.get("release")
        return [SubtitleCandidate(identity, lang.code, str(fid),
                   " ".join(release.split())[:300] if isinstance(release,str) else "",
                   _number(a.get("download_count")) or 0, a.get("hearing_impaired") in (True, 1, "1"))]

    def search(self, movie):
        # machine_translated=exclude is the documented default; explicitly
        # sending default parameters triggers canonical HTTP redirects.
        # The candidate filter still rejects machine-translated rows.
        base = {"type": "movie", "ai_translated": "exclude",
                "order_by": "download_count", "order_direction": "desc"}
        if movie.imdb_id:
            base["imdb_id"] = int(movie.imdb_id[2:])
        else:
            base["tmdb_id"] = movie.tmdb_id
        found, partial = {}, False
        detail = ""
        for language in ("ar", None):
            for page in range(1, 4):
                params = dict(base, page=page)
                if language:
                    params["languages"] = language
                try:
                    data = self._request("GET", "/api/v1/subtitles", params)
                    rows = _rows(data, ("data",))
                except ProviderError:
                    if not found:
                        raise
                    return ProviderBatch(tuple(found.values()), True, detail)
                for row in rows:
                    for item in self._candidate(movie, row):
                        if item.subtitle_id in found and found[item.subtitle_id].language != item.language:
                            raise ProviderError("Conflicting subtitle identity")
                        found.setdefault(item.subtitle_id, item)
                meta = data if isinstance(data, dict) else {}
                total = _number(meta.get("total_pages"))
                if ("page" in meta and _number(meta["page"]) != page
                        or total is not None and (total < page and (rows or page > 1)
                                                  or not rows and page < total)):
                    partial = True
                    detail = detail or "pagination_inconsistent"
                    break
                if total is None:
                    partial = True
                    detail = detail or "pagination_unknown"
                    break
                if page >= total:
                    break
                if page == 3:
                    partial = True
                    detail = detail or "page_limit"
                    break
        return ProviderBatch(tuple(found.values()), partial, detail)

    def download(self, candidate):
        if not isinstance(candidate, SubtitleCandidate) or not _number(candidate.subtitle_id):
            raise ProviderError("Invalid subtitle candidate")
        data = self._request("POST", "/api/v1/download", {}, {"file_id": int(candidate.subtitle_id)})
        url = data.get("link")
        if not isinstance(url, str):
            raise ProviderError("Unapproved subtitle download target")
        from subtitle_download import _target
        _target(url, "www.opensubtitles.com")
        return validate_payload(self._download_transport(url, "www.opensubtitles.com", ""), candidate.language)


class PodnapisiProvider(SubtitleProvider):
    key = "podnapisi"
    host = "www.podnapisi.net"

    def __init__(self, enabled=None, transport=request_json, download_transport=request_bytes):
        self._enabled = (os.getenv("MOVIE_SEARCH_ENABLED", "0") == "1"
                         and os.getenv("PODNAPISI_ENABLED", "1") == "1") if enabled is None else enabled is True
        self._transport, self._download_transport = transport, download_transport

    def configured(self):
        return self._enabled

    def search(self, movie):
        if not self.configured():
            raise ProviderConfigError("Provider not configured")
        if not movie.year:
            return ProviderBatch((), True)
        found, partial = {}, False
        for language in ("ar", None):
            for page in range(1,4):
                params = {"keywords": movie.title, "year": movie.year, "movie_type": "movie", "page": page}
                if language:
                    params["language"] = language
                try:
                    data = self._transport(self.host, "/subtitles/search/advanced", params,
                       {"Accept":"application/json", "User-Agent":"Subot v1.0"})
                    rows = _rows(data, ("data",))
                except ProviderError:
                    if not found:
                        raise
                    return ProviderBatch(tuple(found.values()), True)
                if isinstance(data, dict) and "page" in data and _number(data["page"]) != page:
                    partial = True
                    break
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    f = row.get("movie")
                    if not isinstance(f, dict) or str(f.get("type", "")).casefold() != "movie" or _number(f.get("year")) != movie.year:
                        continue
                    episode = f.get("episode_info")
                    empty_episode = episode in (None, "", {}, []) or (isinstance(episode, dict)
                        and set(episode) <= {"season", "episode"} and all(v in (None, "", 0, "0") for v in episode.values()))
                    if not empty_episode or _title_key(f.get("title")) not in {_title_key(x) for x in (movie.title,*movie.aliases) if _title_key(x)}:
                        continue
                    explicit = ("imdb_id","imdbId","imdb","tmdb_id","tmdbId")
                    if any(f.get(k) not in (None,"") for k in explicit):
                        if _identity(f,movie) is None:
                            continue
                    pid, lang = _id(row.get("id")), normalize_language(row.get("language"))
                    if not pid or not lang:
                        continue
                    flags = row.get("flags", [])
                    if not isinstance(flags,list) or any(x in flags for x in ("machine_translated","ai_translated","foreign_only")):
                        continue
                    releases = [v for key in ("releases", "custom_releases")
                                for v in (row[key] if isinstance(row.get(key), list) else []) if isinstance(v, str)]
                    release = next((v for v in releases if v.strip()), "")
                    item = SubtitleCandidate(movie, lang.code, pid, " ".join(release.split())[:300],
                        _number(row.get("downloads")) or 0, "hearing_impaired" in flags)
                    if pid in found and found[pid].language != item.language:
                        raise ProviderError("Conflicting subtitle identity")
                    found.setdefault(pid,item)
                total = _number(data.get("all_pages")) if isinstance(data,dict) else None
                if total is None:
                    partial = True
                    break
                if page >= total:
                    break
                if not rows or page == 3:
                    partial = True
                    break
        return ProviderBatch(tuple(found.values()), partial)

    def download(self, candidate):
        if not self.configured() or not isinstance(candidate, SubtitleCandidate) or not _id(candidate.subtitle_id):
            raise ProviderError("Invalid subtitle candidate")
        url = "https://www.podnapisi.net/subtitles/" + candidate.subtitle_id + "/download?container=zip"
        try:
            return validate_payload(self._download_transport(url, self.host, ""), candidate.language)
        except ProviderError as exc:
            logging.getLogger(__name__).warning("Subtitle source podnapisi download rejected: %s", safe_failure_detail(exc))
            raise


_SUBTIS_HOST = "api.subt.is"
_SUBTIS_SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_SUBTIS_ID = re.compile(r"[1-9][0-9]{0,11}")
_SUBTIS_STORAGE = re.compile(r"[a-z0-9]{20}\.supabase\.co")


def _subtis_api_path(path):
    if not isinstance(path, str) or len(path) > 4096:
        return False
    prefix = "/v1/titles/search/"
    if path.startswith(prefix):
        try:
            raw = unquote(path[len(prefix):], errors="strict")
        except (ValueError, UnicodeError):
            return False
        return (1 <= len(raw) <= 300 and raw.strip() == raw
                and raw not in (".", "..") and not any(c in raw for c in "/\\")
                and all(ord(c) >= 32 and ord(c) != 127 for c in raw)
                and path == prefix + quote(raw, safe=""))
    prefix = "/v1/subtitles/movie/"
    return (path.startswith(prefix) and len(path[len(prefix):]) <= 256
            and bool(_SUBTIS_SLUG.fullmatch(path[len(prefix):])))


def subtis_configuration_state(env=None):
    """Local readiness only; never return the configured storage hostname."""
    env = os.environ if env is None else env
    if env.get("MOVIE_SEARCH_ENABLED", "0") != "1":
        return "movie_disabled"
    if env.get("SUBTIS_ENABLED", "0") != "1":
        return "disabled"
    if env.get("WYZIE_ALL_SOURCES", "0") == "1":
        return "duplicate_sources"
    host = env.get("SUBTIS_STORAGE_HOST", "")
    if not isinstance(host, str) or not _SUBTIS_STORAGE.fullmatch(host):
        return "storage_unconfirmed"
    return "configured"


def subtis_configured(env=None):
    return subtis_configuration_state(env) == "configured"


def _subtis_storage_target(location, host):
    """One documented public subtitle-bucket hop, never an arbitrary redirect."""
    if not isinstance(location, str) or len(location) > 4096 or not _SUBTIS_STORAGE.fullmatch(host):
        raise ProviderError("Unapproved subtitle download target")
    try:
        u = urlsplit(location)
        prefix = "/storage/v1/object/public/subtitles/"
        if (u.scheme != "https" or u.netloc != host or u.fragment
                or not u.path.startswith(prefix) or any(ord(c) <= 32 or ord(c) == 127 for c in location)
                or "\\" in location):
            raise ValueError
        filename = unquote(u.path[len(prefix):], errors="strict")
        if (not 1 <= len(filename) <= 1024 or filename in (".", "..")
                or any(c in filename for c in "/\\%") or not filename.lower().endswith(".srt")
                or any(ord(c) < 32 or ord(c) == 127 for c in filename)):
            raise ValueError
        params = parse_qsl(u.query, strict_parsing=True, keep_blank_values=True, max_num_fields=1) if u.query else []
        if params and (params[0][0] != "download" or len(params[0][1]) > 1024
                       or any(c in params[0][1] for c in "/\\")
                       or any(ord(c) < 32 or ord(c) == 127 for c in params[0][1])):
            raise ValueError
        return u.path + ("?" + u.query if u.query else "")
    except (ValueError, TypeError, UnicodeError):
        raise ProviderError("Unapproved subtitle download target") from None


def _subtis_download(subtitle_id, storage_host):
    if not isinstance(subtitle_id, str) or not _SUBTIS_ID.fullmatch(subtitle_id):
        raise ProviderError("Invalid subtitle ID")
    if not _SUBTIS_STORAGE.fullmatch(storage_host):
        raise ProviderConfigError("Provider not configured")
    host, target = _SUBTIS_HOST, "/v1/subtitle/link/" + subtitle_id
    for hop in range(2):
        conn = http.client.HTTPSConnection(host, timeout=15, context=ssl.create_default_context())
        try:
            conn.request("GET", target, headers={"Accept":"text/plain, application/x-subrip, application/octet-stream",
                         "Accept-Encoding":"identity", "User-Agent":"Subot v1.0"})
            res = conn.getresponse()
            if hop == 0 and res.status in (302, 303, 307, 308):
                target = _subtis_storage_target(res.getheader("Location"), storage_host)
                host = storage_host
                continue
            if res.status in (401,403):
                raise ProviderAuthError("Download authorization failed", http_status=res.status)
            if res.status in (402,429):
                raise ProviderRateLimitError("Download rate limited", http_status=res.status)
            if res.status != 200:
                raise ProviderError("Download HTTP failure", http_status=res.status)
            if (res.getheader("Content-Encoding") or "identity").lower() != "identity":
                raise ProviderError("Unexpected HTTP content encoding")
            length = res.getheader("Content-Length")
            if length is not None and (not length.isascii() or not length.isdigit() or len(length)>12 or int(length)>MAX_DOWNLOAD):
                raise ProviderError("Download size invalid")
            data = res.read(MAX_DOWNLOAD+1)
            if not data or len(data)>MAX_DOWNLOAD or (length is not None and len(data)!=int(length)):
                raise ProviderError("Download size invalid")
            return data
        except ssl.SSLError:
            raise ProviderError("Download TLS failure") from None
        except socket.gaierror:
            raise ProviderError("Download DNS failure") from None
        except TimeoutError:
            raise ProviderError("Download timeout") from None
        except (OSError, http.client.HTTPException, ValueError):
            raise ProviderError("Download transport failure") from None
        finally:
            conn.close()
    raise ProviderError("Unapproved subtitle download target")


class SubtisProvider(SubtitleProvider):
    """Additional Spanish movie source discovered in Subliminal 2.8.

    Use the documented title/list API instead of the filename/hash cascade,
    since the latter cannot establish canonical identity for title-only search.
    """
    key = "subtis"

    def __init__(self, env=None, transport=request_json, download_transport=_subtis_download):
        env = os.environ if env is None else env
        self._enabled = subtis_configured(env)
        self._storage_host = env.get("SUBTIS_STORAGE_HOST", "")
        self._transport, self._download_transport = transport, download_transport

    def configured(self):
        return self._enabled

    def _request(self, path):
        if not self.configured():
            raise ProviderConfigError("Provider not configured")
        if not _subtis_api_path(path):
            raise ProviderError("Unapproved API endpoint")
        return self._transport(_SUBTIS_HOST, path, {}, {"Accept":"application/json",
                             "Accept-Encoding":"identity","User-Agent":"Subot v1.0"})

    @staticmethod
    def _match_title(row, movie):
        if not isinstance(row,dict) or row.get("type")!="movie" or not movie.imdb_id or movie.year is None:
            return None
        if row.get("imdb_id") != movie.imdb_id or _number(row.get("year")) != movie.year:
            return None
        slug = row.get("slug")
        if not isinstance(slug,str) or len(slug)>256 or not _SUBTIS_SLUG.fullmatch(slug):
            return None
        identity = _identity(dict(row,name=row.get("title_name")),movie)
        return slug if identity is not None else None

    def search(self, movie):
        if not self.configured():
            raise ProviderConfigError("Provider not configured")
        if not movie.imdb_id or movie.year is None:
            return ProviderBatch((),True,"subtis_identity_missing")
        data = self._request("/v1/titles/search/"+quote(movie.title,safe=""))
        if not isinstance(data,dict) or not isinstance(data.get("results"),list) or len(data["results"])>1000:
            raise ProviderError("Unexpected provider response")
        # A unique match in a truncated title result does not establish that
        # it is the only matching slug. Do not request the subtitle list.
        if (_number(data.get("total")) != len(data["results"])
                or any(not isinstance(row,dict) for row in data["results"])):
            return ProviderBatch((),True,"subtis_titles_incomplete")
        slugs = {slug for row in data["results"] if (slug:=self._match_title(row,movie))}
        if not slugs:
            return ProviderBatch((),True,"subtis_title_unmatched")
        if len(slugs)!=1:
            return ProviderBatch((),True,"subtis_title_ambiguous")
        slug = next(iter(slugs))
        data = self._request("/v1/subtitles/movie/"+slug)
        if not isinstance(data,dict) or self._match_title(data.get("title"),movie)!=slug:
            raise ProviderError("Subtis movie identity mismatch")
        rows = data.get("results")
        if not isinstance(rows,list) or len(rows)>1000:
            raise ProviderError("Unexpected provider response")
        found = {}
        partial = _number(data.get("total"))!=len(rows)
        for row in rows:
            if not isinstance(row,dict):
                partial=True
                continue
            sub, group = row.get("subtitle"), row.get("subtitle_group")
            if not isinstance(sub,dict) or not isinstance(group,dict):
                partial=True
                continue
            # Only the independently identified SubDivX upstream, not the
            # SubDL files already present in the existing source registry.
            if group.get("subtitle_group_name")!="SubDivX" or sub.get("is_valid") is not True:
                continue
            if any(sub.get(k) not in (None,0,"0") for k in ("current_season","current_episode")):
                continue
            if any(sub.get(k) not in (None,False,0,"0","") for k in ("ai_translated","machine_translated","foreign_only")):
                continue
            language = sub.get("language")
            if language is not None and (not normalize_language(language) or normalize_language(language).code!="es"):
                continue
            sid = str(sub.get("id")) if type(sub.get("id")) is int else ""
            filename = sub.get("subtitle_file_name")
            if (not _SUBTIS_ID.fullmatch(sid) or sub.get("subtitle_link")!="https://api.subt.is/v1/subtitle/link/"+sid
                    or not isinstance(filename,str) or not filename.lower().endswith(".srt")
                    or _explicit_episode_release(filename)):
                partial=True
                continue
            candidate = SubtitleCandidate(movie,"es",sid," ".join(filename.split())[:300],
                                          upstream_source="subdivx")
            found.setdefault(sid,candidate)
        return ProviderBatch(tuple(found.values()),partial,
                             "subtis_listing_partial" if partial else "")

    def download(self, candidate):
        if (not self.configured() or not isinstance(candidate,SubtitleCandidate)
                or candidate.language!="es" or candidate.upstream_source!="subdivx"
                or not isinstance(candidate.subtitle_id,str) or not _SUBTIS_ID.fullmatch(candidate.subtitle_id)):
            raise ProviderError("Invalid Subtis candidate")
        # Re-establish title and source association before requesting the file.
        if candidate not in self.search(candidate.movie).candidates:
            raise ProviderError("Subtis candidate no longer verified")
        return validate_payload(self._download_transport(candidate.subtitle_id,self._storage_host),"es")


def build_provider_registry():
    """Local constructors only; independent configured sources share global ranking."""
    return ProviderRegistry((SubdlProvider(), SubSourceProvider(), WyzieProvider(),
                             OpenSubtitlesProvider(), PodnapisiProvider(), SubtisProvider()))
