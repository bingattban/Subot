"""Offline metadata integration; no real keys or title lookups."""
from unittest import TestCase
from unittest.mock import Mock,patch
from movie_metadata import OMDbResolver,CombinedMovieResolver,MovieChoice,MovieMatches,_omdb_json
from movie_search_service import MovieSearchService
from providers import MovieQuery,MovieIdentity,ProviderError,ProviderAuthError,ProviderRateLimitError

ROW={"Title":"Example","Year":"2010","Type":"movie","imdbID":"tt1234567"}
EMPTY=MovieMatches((),None,False)
class OMDbTests(TestCase):
    def test_optional_omdb_fallback_and_revalidation(self):
        tm=Mock()
        tm.search.return_value=EMPTY
        tm._request.return_value={"movie_results":[]}
        om=OMDbResolver("test",Mock(side_effect=[{"Response":"True","Search":[ROW],"totalResults":"1"},dict(ROW,Response="True")]))
        service=MovieSearchService(CombinedMovieResolver(tm,om),registry=Mock())
        matches=service.search_movies(MovieQuery("Example",2010))
        self.assertEqual(matches.automatic.selection_id,"tt1234567")
        self.assertEqual(service.resolve_movie(matches),MovieIdentity("Example",2010,None,"tt1234567"))
        with self.assertRaises(ValueError):
            service.resolve_movie(matches,"tt7654321")

    def test_tmdb_exact_unchanged_without_omdb_call(self):
        choice=MovieChoice(42,"Example","Example",2010)
        tm=Mock()
        tm.search.return_value=MovieMatches((choice,),choice,False)
        om=Mock()
        self.assertEqual(CombinedMovieResolver(tm,om).search(MovieQuery("Example",2010)).automatic,choice)
        om.search.assert_not_called()

    def test_nonexact_and_multiple_choices_require_confirmation(self):
        other=dict(ROW,Title="Example Part One")
        om=OMDbResolver("test",Mock(return_value={"Response":"True","Search":[other],"totalResults":"1"}))
        self.assertIsNone(om.search(MovieQuery("Example",2010)).automatic)

    def test_direct_id_verified_and_wrong_id_rejected(self):
        om=OMDbResolver("test",Mock(return_value=dict(ROW,Response="True")))
        self.assertEqual(om.search(MovieQuery("tt1234567")).automatic.imdb_id,"tt1234567")
        with self.assertRaises(ProviderError):
            om.search(MovieQuery("tt7654321"))

    def test_tmdb_direct_identifier(self):
        tm=Mock()
        tm._request.return_value={"id":42,"title":"Example","original_title":"Example","release_date":"2010-01-01"}
        c=CombinedMovieResolver(tm,Mock()).search(MovieQuery("tmdb:42")).automatic
        self.assertEqual(c.selection_id,42)
        tm.search.assert_not_called()

    def test_omdb_type_year_and_quota(self):
        om=OMDbResolver("test",Mock(return_value={"Response":"True","Search":[dict(ROW,Type="series"),dict(ROW,Year="2011")],"totalResults":"2"}))
        self.assertEqual(om.search(MovieQuery("Example",2010)).choices,())
        for message,kind in (("Invalid API key!",ProviderAuthError),("Request limit reached!",ProviderRateLimitError)):
            om._transport.return_value={"Response":"False","Error":message}
            with self.assertRaises(kind):
                om.search(MovieQuery("Example",2010))

    def test_omdb_pagination_partial_and_not_automatic(self):
        om=OMDbResolver("test",Mock(return_value={"Response":"True","Search":[ROW],"totalResults":"100"}))
        m=om.search(MovieQuery("Example",2010))
        self.assertTrue(m.incomplete)
        self.assertIsNone(m.automatic)
        self.assertEqual(om._transport.call_count,2)

    @patch("movie_metadata.http.client.HTTPSConnection")
    def test_omdb_fixed_host_no_redirect(self,conn):
        conn.return_value.getresponse.return_value.status=301
        with self.assertRaises(ProviderError):
            _omdb_json({"apikey":"synthetic","s":"Example"})
        self.assertEqual(conn.call_args.args[0],"www.omdbapi.com")
        conn.return_value.request.assert_called_once()
