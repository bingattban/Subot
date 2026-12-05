"""Exercise the real Argos route orchestration without downloading models."""
import ast
from pathlib import Path
from threading import RLock, local
from types import SimpleNamespace as NS
from unittest import TestCase
from unittest.mock import Mock
from subtitle_quality import usable_translation

FR="Nous devons quitter cet endroit immédiatement."
EN="We should leave this place immediately."
AR="ينبغي أن نغادر هذا المكان فوراً."

def service_class():
    tree=ast.parse((Path(__file__).resolve().parents[1]/"subtitle_service.py").read_text(encoding="utf-8"))
    service=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=="SubtitleService")
    names={"_argos_pair","_translation_available","_install_argos_package","_ensure_translation_route_unlocked",
           "_ensure_translation_route","_get_translation_object","_translate_argos"}
    nodes=[n for n in service.body if isinstance(n,ast.FunctionDef) and n.name in names]
    env={"argostranslate":Mock(),"logger":Mock(),"Path":Path,"usable_translation":usable_translation,"_used_source":Mock()}
    exec(compile(ast.Module(body=nodes,type_ignores=[]),"<pivot-routes>","exec"),env)
    return type("Service",(),{name:env[name] for name in names}),env

class ExplicitPivotTests(TestCase):
    def setUp(self):
        cls,self.env=service_class()
        self.s=cls()
        s=self.s
        s._normalize_lang=lambda x:x
        s._argos_lock=RLock()
        s._translator_local=local()
        s._ready_routes={}
        s.local_argos_path=""
        s._local_argos_installed=False
        s._opus_fallback=False
        s.opus=Mock()
        s.opus.supports.return_value=True
        s.opus.translate_batch.return_value=[AR]
        s._available_packages=[]
        self.graph={}
        self.install=Mock()
        s._install_argos_package=self.install
        self.install.return_value=False
        self.env["argostranslate"].translate.get_installed_languages.side_effect=self.languages

    def languages(self):
        # No implicit composite translations, even after both legs exist.
        codes={code for pair in self.graph for code in pair}
        return [NS(code=code,translations_from=[t for (a,b),t in self.graph.items() if a==code],
                   get_translation=lambda target:None) for code in codes]

    def pair(self,a,b,value):
        translator=Mock()
        translator.to_lang=NS(code=b)
        translator.translate.return_value=value
        self.graph[a,b]=translator
        return translator

    def test_explicit_french_english_opus(self):
        first=self.pair("fr","en",EN)
        self.assertEqual(self.s._translate_argos(FR,"fr"),AR)
        first.translate.assert_called_once_with(FR)
        self.s.opus.translate_batch.assert_called_once_with([EN])
        self.install.assert_called_once_with("fr","ar")
        self.assertFalse(self.s._opus_fallback)
        self.assertEqual(self.s._ready_routes["fr"],"pivot")

    def test_two_argos_legs_without_composite(self):
        self.s.opus.supports.return_value=False
        first=self.pair("fr","en",EN)
        second=self.pair("en","ar",AR)
        self.assertEqual(self.s._translate_argos(FR,"fr"),AR)
        first.translate.assert_called_once_with(FR)
        second.translate.assert_called_once_with(EN)
        self.s.opus.translate_batch.assert_not_called()

    def test_opus_failure_falls_back_to_argos_and_marks_fallback(self):
        self.pair("fr","en",EN)
        self.s.opus.translate_batch.return_value=[EN]
        second=self.pair("en","ar",AR)
        self.assertEqual(self.s._translate_argos(FR,"fr"),AR)
        second.translate.assert_called_once_with(EN)
        self.assertTrue(self.s._opus_fallback)

    def test_direct_route_keeps_priority(self):
        direct=self.pair("fr","ar",AR)
        self.pair("fr","en",EN)
        self.assertEqual(self.s._translate_argos(FR,"fr"),AR)
        direct.translate.assert_called_once_with(FR)
        self.install.assert_not_called()
        self.s.opus.translate_batch.assert_not_called()

    def test_invalid_intermediate_stops_before_arabic(self):
        self.pair("fr","en",FR)
        with self.assertRaises(RuntimeError):
            self.s._translate_argos(FR,"fr")
        self.s.opus.translate_batch.assert_not_called()

    def test_missing_route_not_marked_ready(self):
        with self.assertRaises(RuntimeError):
            self.s._translate_argos(FR,"fr")
        self.assertNotIn("fr",self.s._ready_routes)

    def test_second_leg_install_after_opus_failure(self):
        self.pair("fr","en",EN)
        self.s.opus.translate_batch.return_value=[None]
        def install(a,b):
            if (a,b)==("en","ar"):
                self.pair(a,b,AR)
                return True
            return False
        self.install.side_effect=install
        self.assertEqual(self.s._translate_argos(FR,"fr"),AR)
        self.assertEqual([c.args for c in self.install.call_args_list],[("fr","ar"),("en","ar")])

    def test_fallback_invalid_final_rejected(self):
        self.pair("fr","en",EN)
        self.s.opus.translate_batch.return_value=[None]
        self.pair("en","ar",EN)
        with self.assertRaises(RuntimeError):
            self.s._translate_argos(FR,"fr")
