"""Qualification of shared ranking; strict ordering is not active routing."""
import ast
from pathlib import Path
from typing import Dict, List, Tuple
from unittest import TestCase

from language_policy import LEGACY_POLICY, STRICT_POLICY, STRICT_PRIORITY, legacy_rank
from providers import LANGUAGE_PRIORITY, Language, normalize_language, strict_language_evidence
from runtime_safety import FINGERPRINT_FILES
from tools.publish_space import MANAGED


class SharedLanguagePolicyTests(TestCase):
    def test_all_named_ranks_and_other(self):
        codes = ("ar", "en", "fr", "de", "es", "ru", "zh", "ko", "ja", "fil", "pt")
        evidence = [strict_language_evidence(code) for code in codes]
        self.assertEqual(tuple(item.group for item in evidence), STRICT_PRIORITY)
        self.assertEqual([item.rank for item in evidence], list(range(11)))
        for higher, lower in zip(evidence, evidence[1:]):
            self.assertLess(higher.rank, lower.rank)
        for code, item in zip(codes, evidence):
            self.assertEqual(normalize_language(code).priority_for(STRICT_POLICY), item.rank)

    def test_aliases_and_regional_tags(self):
        groups = {
            "ar": ("ar", "ara", "arb", "ar-SA"),
            "en": ("eng", "en-US"),
            "fr": ("fra", "fre", "fr-CA"),
            "de": ("deu", "ger"),
            "es": ("spa", "es-419"),
            "ru": ("rus",),
            "zh": ("zho", "chi", "zh-Hans", "zh-Hant", "zh-CN", "zh-TW"),
            "ko": ("kor",),
            "ja": ("jpn", "jp"),
            "fil": ("fil", "Filipino", "tl", "tgl", "Tagalog"),
            "OTHER": ("pt", "eo"),
        }
        for expected, aliases in groups.items():
            for alias in aliases:
                with self.subTest(alias=alias):
                    value = strict_language_evidence(alias)
                    self.assertEqual(value.group, expected)
                    self.assertEqual(value.raw_tag, alias)

    def test_script_region_and_engine_codes_remain_distinct(self):
        hans = strict_language_evidence("zh-Hans-CN")
        hant = strict_language_evidence("zh-Hant-TW")
        self.assertEqual((hans.group, hans.script, hans.region), ("zh", "Hans", "CN"))
        self.assertEqual((hant.group, hant.script, hant.region), ("zh", "Hant", "TW"))
        self.assertEqual(strict_language_evidence("zh-TW").script, "")
        self.assertEqual(strict_language_evidence("Traditional Chinese").script, "Hant")
        self.assertEqual(strict_language_evidence("Simplified Chinese").script, "Hans")
        self.assertNotEqual(strict_language_evidence("fil").code,
                            strict_language_evidence("tl").code)
        self.assertNotIn("zh-Hans-CN", repr(hans))

    def test_unknown_malformed_inputs_not_other(self):
        for raw in (None, 7, "", " ", "und", "mul", "zxx", "mis", "und-US",
                    "en--US", "zh-Hans-!", "xx", "en\nUS", "x" * 121):
            with self.subTest(raw=raw):
                self.assertIsNone(strict_language_evidence(raw))

    def test_legacy_provider_contract_unchanged(self):
        self.assertEqual(LANGUAGE_PRIORITY, ("ar", "en", "fr", "de", "es", "ru", "ja"))
        for code in ("ar", "en", "fr", "de", "es", "ru", "ja", "zh", "ko", "fil", "pt"):
            lang = normalize_language(code)
            self.assertEqual(lang.priority, legacy_rank(code))
            self.assertEqual(lang.priority_for(LEGACY_POLICY), lang.priority)
        with self.assertRaises(ValueError):
            Language("und", "Unknown").priority_for(STRICT_POLICY)
        with self.assertRaises(ValueError):
            normalize_language("en").priority_for("invalid")

    def test_new_module_in_publish_and_fingerprint(self):
        self.assertIn("language_policy.py", MANAGED)
        self.assertIn("language_policy.py", FINGERPRINT_FILES)


class URLRankingTests(TestCase):
    @staticmethod
    def service_methods():
        tree = ast.parse((Path(__file__).resolve().parents[1] / "subtitle_service.py").read_text(encoding="utf-8"))
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "SubtitleService")
        names = {"_rank_qualified_caption_tracks", "_rank_foreign_subtitles"}
        nodes = [n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name in names]
        harness = ast.ClassDef(name="Harness", bases=[], keywords=[], body=nodes, decorator_list=[])
        env = {"Dict": Dict, "List": List, "Tuple": Tuple}
        exec(compile(ast.fix_missing_locations(ast.Module(body=[harness], type_ignores=[])),
                     "<ranking>", "exec"), env)
        return env["Harness"]()

    def test_language_first_cross_manual_automatic(self):
        svc = self.service_methods()
        rows = svc._rank_qualified_caption_tracks({"en": [], "fr": [], "zh-Hant": []},
                                                  {"ar": [], "en-US": [], "zh-Hans": []})
        self.assertEqual([(e.raw_tag, kind) for e, kind in rows],
                         [("ar", "automatic"), ("en", "manual"), ("en-US", "automatic"),
                          ("fr", "manual"), ("zh-Hant", "manual"), ("zh-Hans", "automatic")])

    def test_determinism_and_distinct_track_keys(self):
        svc = self.service_methods()
        manual = {"pt": [], "fr-CA": [], "fr": [], "eo": [], "und": []}
        auto = {"fr": [], "fil": [], "ko": [], "ja": [], "zh": []}
        first = svc._rank_qualified_caption_tracks(manual, auto)
        second = svc._rank_qualified_caption_tracks(dict(reversed(list(manual.items()))),
                                                   dict(reversed(list(auto.items()))))
        self.assertEqual(first, second)
        self.assertEqual([e.group for e, _ in first], ["fr", "fr", "fr", "zh", "ko", "ja", "fil", "OTHER", "OTHER"])
        self.assertEqual(sum(e.raw_tag == "fr" for e, _ in first), 2)

    def test_legacy_url_order_is_still_default_path(self):
        svc = self.service_methods()
        svc._normalize_lang = lambda tag: normalize_language(tag).code
        self.assertEqual(svc._rank_foreign_subtitles({"fr": [], "en": [], "ar": []},
                                                    {"ar": [], "en": [], "ja": []}),
                         [("en", "manual"), ("fr", "manual"), ("en", "automatic"), ("ja", "automatic")])
