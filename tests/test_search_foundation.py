"""Offline contract tests for the new, still-isolated search mode."""
import unittest
from providers import (
    LANGUAGE_PRIORITY, MovieIdentity, MovieQuery, ProviderAuthError,
    ProviderConfigError, ProviderRateLimitError, ProviderRegistry,
    SubtitleCandidate, SubtitleProvider, extract_http_url,
    normalize_language, parse_movie_query,
)

MOVIE = MovieIdentity("Example", 2010, 42, "tt1234567")


class FakeProvider(SubtitleProvider):
    def __init__(self, key, results=(), failure=None, enabled=True):
        self.key, self.results, self.failure, self.enabled = key, results, failure, enabled
        self.calls = 0

    def configured(self):
        return self.enabled

    def search(self, movie):
        self.calls += 1
        if self.failure:
            raise self.failure
        return self.results

    def download(self, candidate):
        raise AssertionError("Ranking must not download or translate")


def candidate(language, id, movie=MOVIE, downloads=0, hi=False):
    return SubtitleCandidate(movie, language, id, downloads=downloads, hearing_impaired=hi)


class SearchFoundationTests(unittest.TestCase):
    def test_movie_parser(self):
        for text in ("Inception 2010", "Inception (2010)", "Inception [2010]"):
            self.assertEqual(parse_movie_query(text), MovieQuery("Inception", 2010))
        self.assertEqual(parse_movie_query("1917"), MovieQuery("1917"))
        self.assertEqual(parse_movie_query("2001: A Space Odyssey"), MovieQuery("2001: A Space Odyssey"))
        self.assertEqual(parse_movie_query("فيلم عربي 2020"), MovieQuery("فيلم عربي", 2020))
        self.assertIsNone(parse_movie_query("   "))

    def test_url_has_precedence_and_preserves_query(self):
        url = "https://example.com/video?x=a%2Fb&sig=abc"
        self.assertEqual(extract_http_url(" " + url + " "), url)
        self.assertEqual(extract_http_url("movie 2010 " + url), url)
        self.assertIsNone(parse_movie_query("movie 2010 " + url))

    def test_language_aliases(self):
        for raw, code in (("ara", "ar"), ("arb", "ar"), ("العربية", "ar"),
                          ("ENG", "en"), ("fre", "fr"), ("fr-CA", "fr"),
                          ("ger", "de"), ("es_MX", "es"), ("rus", "ru"),
                          ("jp", "ja"), ("jpn", "ja"), ("pt-BR", "pt")):
            with self.subTest(raw=raw):
                self.assertEqual(normalize_language(raw).code, code)

    def test_all_iso_alpha_2_codes_resolve_exactly(self):
        import pycountry
        for item in pycountry.languages:
            if hasattr(item, "alpha_2"):
                with self.subTest(code=item.alpha_2):
                    resolved = normalize_language(item.alpha_2)
                    self.assertIsNotNone(resolved)
                    self.assertEqual(resolved.code, item.alpha_2)
                    self.assertEqual(resolved.name, item.name)

    def test_english_code_and_language_name_collision(self):
        for raw in ("en", "EN", "en-US", "eng", "English", "English "):
            with self.subTest(raw=raw):
                self.assertEqual(normalize_language(raw).code, "en")
                self.assertEqual(normalize_language(raw).name, "English")
        self.assertEqual(normalize_language("enc").code, "enc")

    def test_priority_language_names(self):
        for code, name in zip(LANGUAGE_PRIORITY, (
            "Arabic", "English", "French", "German", "Spanish", "Russian", "Japanese"
        )):
            with self.subTest(name=name):
                self.assertEqual(normalize_language(name).code, code)

    def test_optional_language_names_without_index(self):
        self.assertEqual(normalize_language("Bangla").code, "bn")
        self.assertEqual(normalize_language("Greek, Modern (1453-)").code, "el")

    def test_unknown_language_inputs_are_safe(self):
        for raw in ("not-a-language", "unknown language", "zz", "zzz",
                    "und", "mul", "zxx", "mis", "", None, 123, "   "):
            with self.subTest(raw=raw):
                self.assertIsNone(normalize_language(raw))

    def test_unknown_language_does_not_abort_registry(self):
        first = FakeProvider("first", [candidate("unknown language", "bad")])
        second = FakeProvider("second", [candidate("en", "good")])
        result = ProviderRegistry([first, second]).search(MOVIE)
        self.assertEqual([x.candidate.subtitle_id for x in result.candidates], ["good"])
        self.assertEqual(result.candidates[0].language.code, "en")
        self.assertEqual(first.calls, 1)
        self.assertEqual(second.calls, 1)

    def test_other_language_has_full_name(self):
        self.assertEqual(normalize_language("eo").name, "Esperanto")
        self.assertEqual(normalize_language("epo").name, "Esperanto")
        self.assertEqual(normalize_language("eo").priority, 7)
        self.assertIsNone(normalize_language("und"))
        self.assertIsNone(normalize_language("not-a-language"))

    def test_all_languages_global_order(self):
        languages = ("it", "ja", "ru", "es", "de", "fr", "en", "ar")
        providers = [FakeProvider(str(i), [candidate(lang, str(i))])
                     for i, lang in enumerate(languages)]
        outcome = ProviderRegistry(providers).search(MOVIE)
        self.assertEqual(tuple(x.language.code for x in outcome.candidates), LANGUAGE_PRIORITY + ("it",))
        self.assertTrue(all(p.calls == 1 for p in providers))

    def test_arabic_beats_first_provider_popularity(self):
        a = FakeProvider("first", [candidate("en", "a", downloads=99999)])
        b = FakeProvider("second", [candidate("ar", "b")])
        result = ProviderRegistry([a,b]).search(MOVIE)
        self.assertEqual(result.candidates[0].provider.key, "second")

    def test_provider_failure_is_partial_not_no_results(self):
        a = FakeProvider("first", failure=ProviderRateLimitError("private payload"))
        b = FakeProvider("second", [candidate("en", "b")])
        result = ProviderRegistry([a,b]).search(MOVIE)
        self.assertTrue(result.incomplete)
        self.assertEqual(result.notes[0], ("first","rate_limited"))
        self.assertEqual(result.candidates[0].language.code, "en")
        self.assertNotIn("private payload", repr(result))

    def test_wrong_movie_id_or_year_rejected(self):
        wrong = [
            candidate("ar", "a", MovieIdentity("Example", 2010, 99, "tt1234567")),
            candidate("ar", "b", MovieIdentity("Example", 2011, 42)),
            candidate("ar", "c", MovieIdentity("Example", 2010, 99)),
            candidate("ar", "d", MovieIdentity("Example", 2010, 42, "tt9999999")),
            candidate("ar", "e", MovieIdentity("Example", 2010, imdb_id="tt7654321")),
        ]
        p = FakeProvider("source", wrong + [candidate("en", "valid")])
        result = ProviderRegistry([p]).search(MOVIE)
        self.assertEqual([x.candidate.subtitle_id for x in result.candidates], ["valid"])

    def test_shared_imdb_and_unknown_year_allowed(self):
        p = FakeProvider("source", [candidate("ar","a",MovieIdentity("Example", imdb_id="tt1234567"))])
        self.assertEqual(len(ProviderRegistry([p]).search(MOVIE).candidates),1)

    def test_quality_and_duplicate_within_language(self):
        p = FakeProvider("source", [
            candidate("en","hi",downloads=999,hi=True),
            candidate("en","low",downloads=5),
            candidate("en","high",downloads=10),
            candidate("en","high",downloads=10)])
        result = ProviderRegistry([p]).search(MOVIE)
        self.assertEqual([x.candidate.subtitle_id for x in result.candidates],["high","low","hi"])

    def test_disabled_and_auth_failure(self):
        disabled = FakeProvider("off",enabled=False)
        denied = FakeProvider("denied",failure=ProviderAuthError("secret"))
        empty = FakeProvider("empty")
        result = ProviderRegistry([disabled,denied,empty]).search(MOVIE)
        self.assertEqual(disabled.calls,0)
        self.assertEqual(result.notes,(("off","not_configured"),("denied","auth_error"),("empty","no_valid_results")))
        self.assertTrue(result.incomplete)

    def test_no_configured_provider(self):
        with self.assertRaises(ProviderConfigError):
            ProviderRegistry([FakeProvider("off",enabled=False)]).search(MOVIE)

    def test_no_results_is_not_failure(self):
        result = ProviderRegistry([FakeProvider("empty")]).search(MOVIE)
        self.assertFalse(result.incomplete)
        self.assertEqual(result.candidates,())

    def test_duplicate_provider_keys_rejected(self):
        with self.assertRaises(ValueError):
            ProviderRegistry([FakeProvider("same"),FakeProvider("same")])

    def test_sources_overlap_and_ranking_is_deterministic(self):
        from threading import Barrier
        barrier = Barrier(2, timeout=5)
        class ConcurrentProvider(FakeProvider):
            def search(self, movie):
                barrier.wait()
                return super().search(movie)
        a = ConcurrentProvider("first", [candidate("en","a")])
        b = ConcurrentProvider("second", [candidate("ar","b")])
        result = ProviderRegistry([a,b]).search(MOVIE)
        self.assertFalse(result.incomplete)
        self.assertEqual([x.provider.key for x in result.candidates],["second","first"])
        self.assertEqual(result.notes,(("first","ok"),("second","ok")))

    def test_unexpected_provider_failure_is_isolated(self):
        a = FakeProvider("first",failure=RuntimeError("private payload"))
        b = FakeProvider("second",[candidate("ar","b")])
        result = ProviderRegistry([a,b]).search(MOVIE)
        self.assertTrue(result.incomplete)
        self.assertEqual(result.notes[0],("first","provider_error"))
        self.assertEqual(result.candidates[0].provider.key,"second")
        self.assertNotIn("private payload",repr(result))
