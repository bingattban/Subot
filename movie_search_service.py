"""Reusable movie-search service; no Telegram or translation-engine coupling."""
from movie_metadata import TMDBResolver
from providers import MovieIdentity, MovieQuery, ProviderError, extract_http_url
from subtitle_download import download_best
from subtitle_providers import build_provider_registry
from movie_search_cache import BoundedCache

SUCCESS_TTL = 10800
EMPTY_TTL = 60


class MovieSearchService:
    """One process-local instance per active provider configuration.

    Successful complete searches are cached for three hours, verified empty
    searches for one minute. Partial results, failures and fallbacks after a
    failed higher-priority download are never cached for later requests.
    """
    def __init__(self, resolver=None, registry=None, cache=None):
        self.resolver = resolver if resolver is not None else TMDBResolver()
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
            (c for c in matches.choices if type(tmdb_id) is int and c.tmdb_id==tmdb_id),None)
        if choice is None or choice not in matches.choices:
            raise ValueError("Movie selection required")
        key = ("identity",choice)
        return self.cache.get_or_load(key,lambda:self.resolver.resolve(matches,tmdb_id),
                                      lambda result:(SUCCESS_TTL,2048))

    def find_subtitle(self, movie):
        if not isinstance(movie,MovieIdentity):
            raise ValueError("Verified movie identity required")
        key = ("subtitle",movie)
        def load():
            # Search every configured provider before attempting downloads.
            # Partial or failed results must not be represented as no matches.
            result = self.registry.search(movie)
            if not result.candidates:
                if result.incomplete:
                    raise ProviderError("Incomplete subtitle search")
                return None
            return download_best(result)
        def policy(result):
            if result is None:
                return EMPTY_TTL,1024
            if result.incomplete:
                return 0,0
            return SUCCESS_TTL,len(result.data)+4096
        return self.cache.get_or_load(key,load,policy)
