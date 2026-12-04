"""Offline TMDB resolver tests: synthetic identities, no real credentials."""
import json
import unittest
from unittest.mock import patch, MagicMock
from providers import MovieQuery, ProviderError, ProviderRateLimitError, ProviderAuthError, ProviderConfigError
from movie_metadata import TMDBResolver, _get_json, MAX_RESPONSE_BYTES, MAX_PAGES

def row(i=12, title="Example", year="2010-01-01", **extra):
    return dict(id=i, title=title, original_title=title, release_date=year, **extra)

def pages(rows, count=1):
    return {"results": rows, "total_pages": count}

class TMDBTests(unittest.TestCase):
    def resolver(self, *responses, **kw):
        self.calls = []
        pending = iter(responses)
        def transport(path, params, headers):
            self.calls.append((path, params, headers))
            data = next(pending)
            if isinstance(data, Exception):
                raise data
            return data
        return TMDBResolver(api_key=kw.get("key","synthetic-key"), access_token=kw.get("token",""), transport=transport)

    def test_exact_title_year_and_verified_ids(self):
        r = self.resolver(pages([row(),row(99,year="2011-01-01")]), row(imdb_id="tt1234567"))
        m = r.search(MovieQuery("Example",2010))
        self.assertEqual(m.automatic.tmdb_id,12)
        self.assertEqual(len(m.choices),1)
        self.assertEqual(r.resolve(m).imdb_id,"tt1234567")
        self.assertEqual(self.calls[0][1]["primary_release_year"],2010)
        self.assertEqual(self.calls[0][1]["include_adult"],"true")
        self.assertEqual(self.calls[1][0],"/3/movie/12")

    def test_original_title_match(self):
        data = row(title="Translated")
        data["original_title"]="Original"
        r=self.resolver(pages([data]))
        self.assertEqual(r.search(MovieQuery("Original",2010)).automatic.tmdb_id,12)

    def test_ambiguous_same_title_requires_selection(self):
        r=self.resolver(pages([row(),row(13)]),row(13,imdb_id="tt7654321"))
        m=r.search(MovieQuery("Example",2010))
        self.assertIsNone(m.automatic)
        with self.assertRaises(ValueError):
            r.resolve(m)
        self.assertEqual(r.resolve(m,13).tmdb_id,13)

    def test_no_year_or_fuzzy_title_requires_confirmation(self):
        for q in (MovieQuery("Example"),MovieQuery("Examp",2010)):
            with self.subTest(query=q):
                r=self.resolver(pages([row()]))
                self.assertIsNone(r.search(q).automatic)

    def test_wrong_year_unknown_year_and_invalid_rows(self):
        r=self.resolver(pages([row(year="2011-01-01"),row(13,year=""),row(14,year="2010-99-99"),row(True),None]))
        self.assertEqual(r.search(MovieQuery("Example",2010)).choices,())

    def test_unoffered_choice_not_requested(self):
        r=self.resolver(pages([row()]))
        m=r.search(MovieQuery("Example",2010))
        with self.assertRaises(ValueError):
            r.resolve(m,999)
        self.assertEqual(len(self.calls),1)

    def test_changed_details_rejected(self):
        for data in (row(13),row(year="2011-01-01"),row(title="Other")):
            with self.subTest(data=data):
                r=self.resolver(pages([row()]),data)
                m=r.search(MovieQuery("Example",2010))
                with self.assertRaises(ProviderError):
                    r.resolve(m)

    def test_missing_imdb_keeps_verified_tmdb(self):
        r=self.resolver(pages([row()]),row(imdb_id="invalid"))
        m=r.search(MovieQuery("Example",2010))
        identity=r.resolve(m)
        self.assertIsNone(identity.imdb_id)
        self.assertEqual(identity.tmdb_id,12)

    def test_pagination_and_deduplication(self):
        r=self.resolver(pages([row()],2),pages([row(),row(13)],2))
        m=r.search(MovieQuery("Example",2010))
        self.assertEqual(len(m.choices),2)
        self.assertIsNone(m.automatic)
        self.assertEqual([c[1]["page"] for c in self.calls],[1,2])

    def test_exact_matches_hide_unrelated_recommendations(self):
        r=self.resolver(pages([row(99,title="Crash"),row(),row(13,title="Example sequel")],1))
        m=r.search(MovieQuery("Example",2010))
        self.assertEqual([c.tmdb_id for c in m.choices],[12])
        self.assertEqual(m.automatic.tmdb_id,12)

    def test_partial_exact_matches_still_require_confirmation(self):
        r=self.resolver(*[pages([row(),row(99,title="Unrelated")],10) for _ in range(MAX_PAGES)])
        m=r.search(MovieQuery("Example",2010))
        self.assertEqual([c.tmdb_id for c in m.choices],[12])
        self.assertIsNone(m.automatic)
        self.assertTrue(m.incomplete)

    def test_bounded_pagination_not_automatic(self):
        r=self.resolver(*[pages([row()],10) for _ in range(MAX_PAGES)])
        m=r.search(MovieQuery("Example",2010))
        self.assertTrue(m.incomplete)
        self.assertIsNone(m.automatic)
        self.assertEqual(len(self.calls),MAX_PAGES)

    def test_bearer_preferred_without_query_key(self):
        r=self.resolver(pages([]),token="synthetic-token")
        r.search(MovieQuery("Example",2010))
        self.assertNotIn("api_key",self.calls[0][1])
        self.assertEqual(self.calls[0][2]["Authorization"],"Bearer synthetic-token")

    def test_not_configured_and_errors(self):
        r=self.resolver(key="")
        with self.assertRaises(ProviderConfigError):
            r.search(MovieQuery("Example"))
        for failure in (ProviderAuthError("denied"),ProviderRateLimitError("quota"),ProviderError("network")):
            r=self.resolver(failure)
            with self.assertRaises(type(failure)):
                r.search(MovieQuery("Example"))

    def test_malformed_response_rejected(self):
        for data in ({},{"results":[],"total_pages":"1"},{"success":False},[]):
            r=self.resolver(data)
            with self.assertRaises(ProviderError):
                r.search(MovieQuery("Example"))

    def test_url_not_sent_to_metadata(self):
        r=self.resolver()
        with self.assertRaises(ValueError):
            r.search(MovieQuery("https://example.com/video"))
        self.assertEqual(self.calls,[])

    @patch("movie_metadata.http.client.HTTPSConnection")
    def test_fixed_host_and_no_redirect(self, connection):
        client=connection.return_value
        client.getresponse.return_value.status=302
        with self.assertRaises(ProviderError):
            _get_json("/3/search/movie",{"query":"Example"},{"Authorization":"Bearer synthetic"})
        self.assertEqual(connection.call_args.args[0],"api.themoviedb.org")
        self.assertEqual(client.request.call_count,1)
        client.close.assert_called_once()

    @patch("movie_metadata.http.client.HTTPSConnection")
    def test_bounded_response(self, connection):
        client=connection.return_value
        response=client.getresponse.return_value
        response.status=200
        response.read.return_value=b"x"*(MAX_RESPONSE_BYTES+1)
        with self.assertRaises(ProviderError):
            _get_json("/3/search/movie",{}, {})
        response.read.assert_called_once_with(MAX_RESPONSE_BYTES+1)

    @patch("movie_metadata.http.client.HTTPSConnection")
    def test_http_status_errors(self, connection):
        for status, error in ((401,ProviderAuthError),(403,ProviderAuthError),(429,ProviderRateLimitError),(500,ProviderError)):
            connection.return_value.getresponse.return_value.status=status
            with self.assertRaises(error):
                _get_json("/3/search/movie",{},{})

    @patch("movie_metadata.http.client.HTTPSConnection")
    def test_json_and_invalid_endpoint(self, connection):
        response=connection.return_value.getresponse.return_value
        response.status=200
        response.read.return_value=json.dumps(pages([])).encode()
        self.assertEqual(_get_json("/3/search/movie",{},{}),pages([]))
        with self.assertRaises(ProviderError):
            _get_json("https://example.com/",{}, {})
