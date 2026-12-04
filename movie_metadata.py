"""TMDB movie identity resolver for the isolated ready-made subtitle path.

No network or credential access at import time; never invoked for video URLs.
An ambiguous or non-exact title requires explicit selection by the caller.
"""
from dataclasses import dataclass
from datetime import date
import http.client
import json
import os
import re
import ssl
import unicodedata
from urllib.parse import urlencode

from providers import MovieIdentity, MovieQuery, ProviderError, ProviderAuthError, ProviderConfigError, ProviderRateLimitError, extract_http_url

HOST = "api.themoviedb.org"
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_PAGES = 3
MAX_CHOICES = 20


def _title_key(value):
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def _year(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        return None
    try:
        return date.fromisoformat(value).year
    except ValueError:
        return None


def _text(value):
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())[:300]


def _get_json(path, params, headers):
    """Fixed HTTPS host, bounded JSON, no redirects or secret-bearing errors."""
    if not re.fullmatch(r"/3/(?:search/movie|movie/[1-9][0-9]*)", path):
        raise ProviderError("Invalid metadata endpoint")
    conn = http.client.HTTPSConnection(HOST, timeout=10, context=ssl.create_default_context())
    try:
        conn.request("GET", path + "?" + urlencode(params), headers=headers)
        response = conn.getresponse()
        if response.status == 429:
            raise ProviderRateLimitError("Metadata rate limited")
        if response.status in (401, 403):
            raise ProviderAuthError("Metadata authorization failed")
        if response.status != 200:
            raise ProviderError("Metadata request failed")
        raw = response.read(MAX_RESPONSE_BYTES + 1)
        if len(raw) > MAX_RESPONSE_BYTES:
            raise ProviderError("Metadata response too large")
        result = json.loads(raw)
        if not isinstance(result, dict):
            raise ProviderError("Invalid metadata response")
        return result
    except (OSError, http.client.HTTPException, ValueError, RecursionError):
        raise ProviderError("Metadata request or response invalid") from None
    finally:
        conn.close()


@dataclass(frozen=True)
class MovieChoice:
    tmdb_id: int
    title: str
    original_title: str
    year: int | None

    @property
    def exact_titles(self):
        return {_title_key(self.title), _title_key(self.original_title)} - {""}


@dataclass(frozen=True)
class MovieMatches:
    choices: tuple[MovieChoice, ...]
    automatic: MovieChoice | None
    incomplete: bool


class TMDBResolver:
    def __init__(self, api_key=None, access_token=None, transport=_get_json):
        self._key = (os.environ.get("TMDB_API_KEY", "") if api_key is None else api_key).strip()
        self._token = (os.environ.get("TMDB_ACCESS_TOKEN", "") if access_token is None else access_token).strip()
        self._transport = transport

    def configured(self):
        return bool(self._key or self._token)

    def _request(self, path, params):
        if not self.configured():
            raise ProviderConfigError("TMDB not configured")
        headers = {"Accept": "application/json"}
        params = dict(params)
        if self._token:
            headers["Authorization"] = "Bearer " + self._token
        else:
            params["api_key"] = self._key
        try:
            result = self._transport(path, params, headers)
        except ProviderError:
            raise
        except (OSError, ValueError, http.client.HTTPException):
            raise ProviderError("Metadata request failed") from None
        if not isinstance(result, dict) or result.get("success") is False:
            raise ProviderError("Invalid metadata response")
        return result

    def search(self, query: MovieQuery) -> MovieMatches:
        if not isinstance(query, MovieQuery) or not _text(query.title) or len(query.title) > 300 or extract_http_url(query.title):
            raise ValueError("Invalid movie query")
        if query.year is not None and (type(query.year) is not int or not 1880 <= query.year <= 2099):
            raise ValueError("Invalid movie year")
        params = {"query": query.title, "language": "en-US", "include_adult": "false"}
        if query.year is not None:
            params["primary_release_year"] = query.year
        choices = {}
        incomplete = False
        total = 1
        for page in range(1, MAX_PAGES + 1):
            data = self._request("/3/search/movie", dict(params, page=page))
            rows = data.get("results")
            pages = data.get("total_pages")
            if not isinstance(rows, list) or type(pages) is not int or pages < 0 or (rows and pages < page):
                raise ProviderError("Invalid metadata pagination")
            total = pages
            for row in rows:
                if not isinstance(row, dict):
                    continue
                movie_id = row.get("id")
                title, original = _text(row.get("title")), _text(row.get("original_title"))
                year = _year(row.get("release_date"))
                if type(movie_id) is not int or movie_id <= 0 or not (title or original):
                    continue
                if query.year is not None and year != query.year:
                    continue
                choice = MovieChoice(movie_id, title or original, original, year)
                if movie_id in choices and choices[movie_id] != choice:
                    raise ProviderError("Conflicting movie identity")
                choices[movie_id] = choice
            if page >= total:
                break
        incomplete = total > MAX_PAGES or len(choices) > MAX_CHOICES
        key = _title_key(query.title)
        exact = [c for c in choices.values() if key in c.exact_titles]
        ordered = sorted(choices.values(), key=lambda c: key not in c.exact_titles)
        # When the search actually has exact title matches, do not display
        # unrelated recommendations from TMDB's broad search. Preserve the
        # incomplete flag and never silently auto-select from partial pages.
        if exact:
            ordered = exact
        # A unique exact title with a verified requested year is safe to auto-select.
        # Without a year or for aliases/fuzzy matches, require user confirmation.
        auto = exact[0] if query.year is not None and len(exact) == 1 and not incomplete else None
        return MovieMatches(tuple(ordered[:MAX_CHOICES]), auto, incomplete)

    def resolve(self, matches: MovieMatches, tmdb_id=None) -> MovieIdentity:
        """Resolve only an offered choice, or the verified automatic match."""
        if tmdb_id is None:
            choice = matches.automatic
        else:
            choice = next((c for c in matches.choices if type(tmdb_id) is int and c.tmdb_id == tmdb_id), None)
        if choice is None:
            raise ValueError("Movie selection required")
        data = self._request(f"/3/movie/{choice.tmdb_id}", {"language": "en-US"})
        if type(data.get("id")) is not int or data["id"] != choice.tmdb_id:
            raise ProviderError("Movie identity mismatch")
        year = _year(data.get("release_date"))
        if choice.year is not None and year != choice.year:
            raise ProviderError("Movie year mismatch")
        title, original = _text(data.get("title")), _text(data.get("original_title"))
        if not ({_title_key(title), _title_key(original)} & choice.exact_titles):
            raise ProviderError("Movie title mismatch")
        imdb = data.get("imdb_id")
        if not isinstance(imdb, str) or not re.fullmatch(r"tt[0-9]{7,}", imdb):
            imdb = None
        return MovieIdentity(title or original, year, choice.tmdb_id, imdb)
