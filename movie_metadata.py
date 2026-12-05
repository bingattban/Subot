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
    if not re.fullmatch(r"/3/(?:search/movie|movie/[1-9][0-9]*|find/tt[0-9]{7,12})", path):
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
    tmdb_id: int | None
    title: str
    original_title: str
    year: int | None
    imdb_id: str | None = None

    @property
    def selection_id(self):
        return self.tmdb_id if self.tmdb_id is not None else self.imdb_id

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
        params = {"query": query.title, "language": "en-US", "include_adult": "true"}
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
        return MovieIdentity(title or original, year, choice.tmdb_id, imdb,
                             tuple(x for x in (original,) if x and x != (title or original)))


_IMDB = re.compile(r"tt[0-9]{7,12}", re.I)
_TMDB = re.compile(r"tmdb\s*:\s*([1-9][0-9]{0,11})", re.I)

def _omdb_json(params):
    conn = http.client.HTTPSConnection("www.omdbapi.com", timeout=10, context=ssl.create_default_context())
    try:
        conn.request("GET", "/?" + urlencode(params), headers={"Accept":"application/json"})
        response = conn.getresponse()
        if response.status in (401,403):
            raise ProviderAuthError("OMDb authorization failed")
        if response.status == 429:
            raise ProviderRateLimitError("OMDb quota")
        if response.status != 200:
            raise ProviderError("OMDb HTTP failure")
        raw = response.read(MAX_RESPONSE_BYTES+1)
        if len(raw)>MAX_RESPONSE_BYTES:
            raise ProviderError("OMDb response too large")
        return json.loads(raw)
    except (OSError,ValueError,http.client.HTTPException,RecursionError):
        raise ProviderError("OMDb transport or JSON failure") from None
    finally:
        conn.close()

class OMDbResolver:
    def __init__(self, api_key=None, transport=_omdb_json):
        self._key=(os.getenv("OMDB_API_KEY","") if api_key is None else api_key).strip()
        self._transport=transport

    def configured(self):
        return bool(self._key)

    def _request(self, **params):
        if not self.configured():
            raise ProviderConfigError("OMDb not configured")
        data=self._transport(dict(params,apikey=self._key,type="movie",r="json"))
        if not isinstance(data,dict):
            raise ProviderError("Invalid OMDb response")
        if data.get("Response")=="False":
            error=data.get("Error")
            if error in ("Movie not found!","Incorrect IMDb ID."):
                return None
            if error in ("Invalid API key!","No API key provided."):
                raise ProviderAuthError("OMDb authorization failed")
            if error in ("Request limit reached!","Request limit reached"):
                raise ProviderRateLimitError("OMDb quota")
            raise ProviderError("OMDb rejected request")
        if data.get("Response")!="True":
            raise ProviderError("Invalid OMDb response")
        return data

    @staticmethod
    def choice(row, year=None):
        if not isinstance(row,dict) or row.get("Type")!="movie":
            return None
        ident=row.get("imdbID")
        title=_text(row.get("Title"))
        y=row.get("Year")
        y=int(y) if isinstance(y,str) and re.fullmatch(r"[0-9]{4}",y) else None
        if not isinstance(ident,str) or not _IMDB.fullmatch(ident) or not title or y is None or not 1880<=y<=2099 or (year is not None and y!=year):
            return None
        return MovieChoice(None,title,title,y,ident.lower())

    def by_id(self, ident, year=None):
        data=self._request(i=ident)
        if data is None:
            return None
        choice=self.choice(data,year)
        if choice is None or choice.imdb_id!=ident:
            raise ProviderError("OMDb movie identity mismatch")
        return choice

    def search(self, query):
        ident=_IMDB.fullmatch(query.title)
        if ident:
            choice=self.by_id(ident[0].lower(),query.year)
            return MovieMatches((choice,) if choice else (),choice,False)
        params={"s":query.title}
        if query.year is not None:
            params["y"]=query.year
        found={}
        partial=False
        for page in (1,2):
            data=self._request(**params,page=page)
            if data is None:
                if page>1:
                    partial=True
                break
            rows=data.get("Search")
            count=data.get("totalResults")
            if not isinstance(rows,list) or not isinstance(count,str) or not re.fullmatch(r"[0-9]{1,9}",count):
                raise ProviderError("Invalid OMDb pagination")
            for row in rows:
                choice=self.choice(row,query.year)
                if choice:
                    if choice.imdb_id in found and found[choice.imdb_id]!=choice:
                        raise ProviderError("Conflicting OMDb movie identity")
                    found[choice.imdb_id]=choice
            if int(count)<=page*10:
                break
            if not rows or page==2:
                partial=True
                break
        # Exact results first; a title variant always needs confirmation.
        exact=[c for c in found.values() if _title_key(query.title) in c.exact_titles]
        ordered=exact or list(found.values())
        auto=exact[0] if query.year is not None and len(exact)==1 and not partial else None
        return MovieMatches(tuple(ordered[:MAX_CHOICES]),auto,partial or len(ordered)>MAX_CHOICES)

    def resolve(self, choice):
        current=self.by_id(choice.imdb_id,choice.year)
        if current is None or not current.exact_titles & choice.exact_titles:
            raise ProviderError("OMDb movie identity mismatch")
        return MovieIdentity(current.title,current.year,None,current.imdb_id)


class CombinedMovieResolver:
    """TMDB first; optional OMDb fallback, never invent or join movie IDs."""
    def __init__(self, tmdb=None, omdb=None):
        self.tmdb=tmdb if tmdb is not None else TMDBResolver()
        self.omdb=omdb if omdb is not None else OMDbResolver()

    def configured(self):
        return self.tmdb.configured() or self.omdb.configured()

    def _tmdb_choice(self, data, year=None):
        if not isinstance(data,dict):
            return None
        ident=data.get("id")
        title,original=_text(data.get("title")),_text(data.get("original_title"))
        y=_year(data.get("release_date"))
        if type(ident) is not int or ident<=0 or not (title or original) or (year is not None and y!=year):
            return None
        return MovieChoice(ident,title or original,original,y)

    def _find_imdb(self, imdb, year=None):
        data=self.tmdb._request("/3/find/"+imdb,{"external_source":"imdb_id","language":"en-US"})
        rows=data.get("movie_results")
        if not isinstance(rows,list):
            raise ProviderError("Invalid TMDB external ID response")
        choices=tuple(dict.fromkeys(c for row in rows if (c:=self._tmdb_choice(row,year))))
        # Only a single verified detail response can automatically resolve.
        verified=[]
        for c in choices[:MAX_CHOICES]:
            detail=self.tmdb.resolve(MovieMatches((c,),c,False))
            if detail.imdb_id==imdb:
                verified.append(MovieChoice(c.tmdb_id,c.title,c.original_title,c.year,imdb))
        return MovieMatches(tuple(verified),verified[0] if len(verified)==1 and len(choices)==1 else None,len(choices)>MAX_CHOICES)

    def search(self, query):
        direct=_TMDB.fullmatch(query.title)
        if direct:
            ident=int(direct[1])
            data=self.tmdb._request(f"/3/movie/{ident}",{"language":"en-US"})
            choice=self._tmdb_choice(data,query.year)
            if choice is None or choice.tmdb_id!=ident:
                raise ProviderError("TMDB movie identity mismatch")
            return MovieMatches((choice,),choice,False)
        imdb=_IMDB.fullmatch(query.title)
        failure=None
        primary=MovieMatches((),None,False)
        if self.tmdb.configured():
            try:
                primary=self._find_imdb(imdb[0].lower(),query.year) if imdb else self.tmdb.search(query)
            except ProviderError as exc:
                failure=exc
        if primary.automatic is not None or (primary.choices and not self.omdb.configured()):
            return primary
        if not self.omdb.configured():
            if failure:
                raise failure
            if not self.tmdb.configured():
                raise ProviderConfigError("Metadata not configured")
            return primary
        try:
            secondary=self.omdb.search(query)
        except ProviderError:
            if primary.choices:
                return MovieMatches(primary.choices,None,True)
            raise
        # Never merge by title alone: different IDs can represent remakes.
        # Existing choices remain selectable; ambiguous results require user choice.
        combined=tuple((primary.choices+secondary.choices)[:MAX_CHOICES])
        incomplete=primary.incomplete or secondary.incomplete or failure is not None or len(primary.choices)+len(secondary.choices)>MAX_CHOICES
        auto=secondary.automatic if not primary.choices and not incomplete else None
        # A directly verified IMDb ID remains unambiguous during TMDB outage.
        if imdb and not primary.choices and secondary.automatic:
            auto=secondary.automatic
        return MovieMatches(combined,auto,incomplete)

    def resolve(self, matches, tmdb_id=None):
        choice=matches.automatic if tmdb_id is None else next((c for c in matches.choices if c.selection_id==tmdb_id and type(c.selection_id) is type(tmdb_id)),None)
        if choice is None or choice not in matches.choices:
            raise ValueError("Movie selection required")
        if choice.tmdb_id is not None:
            result=self.tmdb.resolve(matches,choice.tmdb_id)
            if choice.imdb_id and result.imdb_id!=choice.imdb_id:
                raise ProviderError("Movie identity mismatch")
            return result
        result=self.omdb.resolve(choice)
        if self.tmdb.configured():
            try:
                found=self._find_imdb(result.imdb_id,result.year)
                if found.automatic:
                    linked=self.tmdb.resolve(found,found.automatic.tmdb_id)
                    if linked.imdb_id==result.imdb_id:
                        aliases=tuple(dict.fromkeys(x for x in (result.title,*linked.aliases) if x!=linked.title))
                        return MovieIdentity(linked.title,linked.year,linked.tmdb_id,linked.imdb_id,aliases)
            except ProviderError:
                pass
        return result
