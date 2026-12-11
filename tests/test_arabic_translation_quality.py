"""Offline checks for conservative translation quality and fallback routing."""
import ast
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock
from subtitle_quality import usable_translation, TRANSLATION_VALIDATION_REVISION
from nllb_engine import LANGS

ROOT=Path(__file__).resolve().parents[1]
EN="We should leave this place immediately."
AR="ينبغي أن نغادر هذا المكان فوراً."
FR="Nous devons quitter cet endroit immédiatement."

def methods():
    tree=ast.parse((ROOT/"subtitle_service.py").read_text(encoding="utf-8"))
    service=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=="SubtitleService")
    names={"_translate_batch_fast","_lookup_translation","_translate_argos"}
    nodes=[n for n in service.body if isinstance(n,ast.FunctionDef) and n.name in names]
    env={"usable_translation":usable_translation,"LANGS":LANGS,"_used_source":Mock(),
         "Optional":__import__("typing").Optional}
    exec(compile(ast.Module(body=nodes,type_ignores=[]),"<translation-routing>","exec"),env)
    return env

class QualityGuardTests(TestCase):
    def test_rejects_empty_and_invalid_types(self):
        for value in (None,False,1,[],{}, "", "   ", "hello\x00world"):
            with self.subTest(value=value):
                self.assertFalse(usable_translation(EN,value,"en"))

    def test_long_foreign_echo_rejected(self):
        self.assertFalse(usable_translation(EN,EN,"en"))
        self.assertFalse(usable_translation(EN,"WE should leave this place immediately!", "en"))
        self.assertFalse(usable_translation(FR,FR,"fr"))
        self.assertFalse(usable_translation("これはとても長い文章です","これはとても長い文章です","ja"))

    def test_preserves_short_names_numbers_and_mixed_arabic(self):
        for text in ("John Smith","NASA","2026","...","OK","الملف PDF جاهز الآن"):
            with self.subTest(text=text):
                self.assertTrue(usable_translation(text,text,"en"))
        self.assertTrue(usable_translation(EN,AR,"en"))
        self.assertTrue(usable_translation(AR,AR,"ar"))

    def test_no_claim_to_semantic_validation(self):
        self.assertTrue(usable_translation(EN,"A different sentence", "en"))
        self.assertFalse(usable_translation(EN,"...", "en"))

class RoutingTests(TestCase):
    def setUp(self):
        self.env=methods()
        self.s=Mock()
        self.s._normalize_lang.side_effect=lambda s:s
        self.s._lookup_translation.return_value=None
        self.s.opus.revision="opus"
        self.s.nllb.revision="nllb"
        self.s.opus.translate_batch.return_value=[AR]
        self.s.nllb.translate_batch.return_value=[AR]
        self.s._translate_argos.return_value=AR
        self.s._opus_fallback=False

    def batch(self,texts,source="en"):
        return self.env["_translate_batch_fast"](self.s,texts,source)

    def test_healthy_opus_cached_and_deduplicated(self):
        self.assertEqual(self.batch([EN,EN]),[AR,AR])
        self.s.opus.translate_batch.assert_called_once_with([EN])
        self.s.nllb.translate_batch.assert_not_called()
        self.s.translation_memory.set_many.assert_called_once_with("en","ar",[(EN,AR)])
        self.assertFalse(self.s._opus_fallback)

    def test_two_valid_cues_saved_in_one_batch(self):
        second="We will return tomorrow."
        translated="سنعود غداً."
        self.s.opus.translate_batch.return_value=[AR,translated]
        self.assertEqual(self.batch([EN,second,EN]),[AR,translated,AR])
        self.s.translation_memory.set_many.assert_called_once_with("en","ar",[(EN,AR),(second,translated)])
        self.s.translation_memory.set.assert_not_called()

    def test_opus_echo_falls_back_to_nllb_without_primary_cache(self):
        self.s.opus.translate_batch.return_value=[EN]
        self.assertEqual(self.batch([EN]),[AR])
        self.s.nllb.translate_batch.assert_called_once_with([EN],"en")
        self.s._translate_argos.assert_not_called()
        self.s.translation_memory.set_many.assert_not_called()
        self.assertTrue(self.s._opus_fallback)

    def test_both_neural_echoes_fall_back_to_argos(self):
        self.s.opus.translate_batch.return_value=[EN]
        self.s.nllb.translate_batch.return_value=[EN]
        self.assertEqual(self.batch([EN]),[AR])
        self.s._translate_argos.assert_called_once_with(EN,"en")
        self.s.translation_memory.set_many.assert_not_called()
        self.assertTrue(self.s._opus_fallback)

    def test_nllb_primary_nonenglish(self):
        self.assertEqual(self.batch([FR],"fr"),[AR])
        self.s.opus.translate_batch.assert_not_called()
        self.s.nllb.translate_batch.assert_called_once_with([FR],"fr")
        self.s.translation_memory.set_many.assert_called_once_with("fr","ar",[(FR,AR)])

    def test_invalid_final_result_never_cached(self):
        self.s.opus.translate_batch.return_value=[None]
        self.s.nllb.translate_batch.return_value=[None]
        self.s._translate_argos.return_value=EN
        with self.assertRaises(RuntimeError):
            self.batch([EN])
        self.s.translation_memory.set_many.assert_not_called()

    def test_argos_no_neural_route_still_cached(self):
        self.s.opus.revision=self.s.nllb.revision="off"
        self.assertEqual(self.batch([EN]),[AR])
        self.s.translation_memory.set_many.assert_called_once_with("en","ar",[(EN,AR)])

    def test_trusted_lookup_preserved_without_models(self):
        self.s._lookup_translation.return_value="Approved phrase"
        self.assertEqual(self.batch([EN]),["Approved phrase"])
        self.s.opus.translate_batch.assert_not_called()
        self.s.translation_memory.set_many.assert_not_called()

    def test_invalid_memory_and_corpus_ignored(self):
        self.s.personal_glossary.lookup.return_value=None
        self.s.use_glossary=False
        self.s.subtitle_corpus.lookup.return_value=EN
        self.s.translation_memory.get.return_value=EN
        lookup=self.env["_lookup_translation"]
        self.assertIsNone(lookup(self.s,EN,"en"))
        self.s.translation_memory.get.return_value=AR
        self.assertEqual(lookup(self.s,EN,"en"),AR)
        self.s.subtitle_corpus.lookup.return_value=AR
        self.assertEqual(lookup(self.s,EN,"en"),AR)

    def test_user_glossary_priority_unchanged(self):
        self.s.personal_glossary.lookup.return_value="Approved phrase"
        self.assertEqual(self.env["_lookup_translation"](self.s,EN,"en"),"Approved phrase")
        self.s.subtitle_corpus.lookup.assert_not_called()

    def test_actual_argos_rejects_none_and_echo(self):
        translator=self.s._get_translation_object.return_value
        argos=self.env["_translate_argos"]
        for value in (None,EN,"  "):
            translator.translate.return_value=value
            with self.assertRaises(RuntimeError):
                argos(self.s,EN,"en")
        translator.translate.return_value=" "+AR+" "
        self.assertEqual(argos(self.s,EN,"en"),AR)

    def test_revision_in_translated_cache_not_raw_asr(self):
        tree=ast.parse((ROOT/"subtitle_service.py").read_text())
        service=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=="SubtitleService")
        for name in ("_cache_key","_memory_namespace","_transcript_key"):
            fn=next(n for n in service.body if isinstance(n,ast.FunctionDef) and n.name==name)
            refs={n.id for n in ast.walk(fn) if isinstance(n,ast.Name)}
            self.assertEqual("TRANSLATION_VALIDATION_REVISION" in refs,name!="_transcript_key")
        self.assertTrue(TRANSLATION_VALIDATION_REVISION)


class UnifiedTranslationBatchTests(TestCase):
    def setUp(self):
        self.env=methods()
        self.s=Mock()
        self.s._normalize_lang.side_effect=lambda s:s
        self.s._lookup_translation.return_value=None
        self.s.opus.revision=self.s.nllb.revision="off"
        self.s._opus_fallback=False

    def test_argos_deduplicates_and_persists_once_in_original_order(self):
        second="We will return tomorrow."
        ar2="سنعود غداً."
        self.s._translate_argos.side_effect=[AR,ar2]
        batch=self.env["_translate_batch_fast"]
        self.assertEqual(batch(self.s,[EN,second,"  "+EN+"  "],"en"),[AR,ar2,AR])
        self.assertEqual(self.s._translate_argos.call_count,2)
        self.assertEqual(self.s._lookup_translation.call_count,2)
        self.s.translation_memory.set_many.assert_called_once_with("en","ar",[(EN,AR),(second,ar2)])
        self.s.opus.translate_batch.assert_not_called()
        self.s.nllb.translate_batch.assert_not_called()

    def test_late_fallback_does_not_persist_earlier_primary_results(self):
        second="We will return tomorrow."
        self.s.opus.revision="opus"
        self.s.opus.translate_batch.return_value=[AR,None]
        self.s._translate_argos.return_value="سنعود غداً."
        batch=self.env["_translate_batch_fast"]
        self.assertEqual(batch(self.s,[EN,second],"en"),[AR,"سنعود غداً."])
        self.assertTrue(self.s._opus_fallback)
        self.s.translation_memory.set_many.assert_not_called()

    def subtitle_runner(self):
        import hashlib
        from itertools import islice
        from contextvars import ContextVar
        from subtitle_quality import context_groups
        from resume_store import digest
        tree=ast.parse((ROOT/"subtitle_service.py").read_text(encoding="utf-8"))
        service=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=="SubtitleService")
        fn=next(n for n in service.body if isinstance(n,ast.FunctionDef) and n.name=="_translate_subtitle_content_impl")
        env=dict(self.env,ProgressCallback=object,hashlib=hashlib,islice=islice,
                 digest=digest,context_groups=context_groups,_TRANSLATION_SOURCES=ContextVar("test_sources",default=set()))
        exec(compile(ast.Module(body=[fn],type_ignores=[]),"<subtitle-batch>","exec"),env)
        return env["_translate_subtitle_content_impl"]

    def test_full_subtitle_uses_batch_even_without_neural_route_and_resumes(self):
        run=self.subtitle_runner()
        self.s._has_neural_route.return_value=False
        self.s.context_translation=False
        self.s.personal_glossary.lookup.return_value=None
        self.s.use_glossary=False
        self.s.opus_batch_size=16
        self.s._parse_srt_blocks.return_value=[
            ("00:00:01,000 --> 00:00:02,000",[EN]),
            ("00:00:03,000 --> 00:00:04,000",[EN]),
            ("00:00:05,000 --> 00:00:06,000",["We will return tomorrow."])]
        self.s._cache_key.return_value="fixture"
        saved={}
        self.s.resume_store.read_batch.side_effect=lambda key,count:saved.get(key)
        self.s.resume_store.save_batch.side_effect=lambda key,values:saved.update({key:list(values)})
        self.s._translate_argos.side_effect=[AR,"سنعود غداً."]
        self.s._translate_batch_fast.side_effect=lambda texts,lang:self.env["_translate_batch_fast"](self.s,texts,lang)
        result=run(self.s,"fixture srt","en")
        self.assertEqual(result.count(AR),2)
        self.assertIn("00:00:03,000 --> 00:00:04,000",result)
        self.assertIn("00:00:05,000 --> 00:00:06,000",result)
        self.s._translate_batch_fast.assert_called_once()
        self.s._translate_text_fast.assert_not_called()
        self.assertEqual(self.s._translate_argos.call_count,2)
        self.s.resume_store.save_batch.assert_called_once()
        self.s.translation_memory.set_many.assert_called_once()
        self.assertEqual(run(self.s,"fixture srt","en"),result)
        self.s._translate_batch_fast.assert_called_once()
        self.assertEqual(self.s._translate_argos.call_count,2)


    def test_context_preserves_approved_cues_and_rejects_stale_checkpoint(self):
        run=self.subtitle_runner()
        self.s.context_translation=True
        self.s.opus_batch_size=16
        self.s.use_glossary=True
        self.s._cache_key.return_value="context-fixture"
        first, second = "I have your back", "and we will leave immediately."
        approved, arabic = "أنا إلى جانبك", "وسنغادر فوراً."
        timings = ["00:00:01,000 --> 00:00:02,000",
                   "00:00:02,100 --> 00:00:04,000"]
        self.s._parse_srt_blocks.return_value=list(zip(timings, [[first],[second]]))
        self.s.personal_glossary.lookup.side_effect=lambda t,l: approved if t==first else None
        self.s.translation_memory.lookup_glossary.side_effect=lambda t,l: arabic if t==second else None
        self.s.resume_store.read_batch.return_value=["ترجمة قديمة",second]
        self.s._translate_batch_fast.return_value=[approved,arabic]
        output=run(self.s,"fixture","en")
        self.s._translate_batch_fast.assert_called_once_with([first,second],"en")
        self.assertEqual(output.count("-->"),2)
        for timing, text in zip(timings,[approved,arabic]):
            self.assertIn(timing+"\n"+text,output)
        self.s.resume_store.save_batch.assert_called_once()

    def test_resume_echo_retranslated_and_invalid_fresh_batch_not_saved(self):
        run=self.subtitle_runner()
        self.s.context_translation=False
        self.s.opus_batch_size=16
        self.s.use_glossary=False
        self.s.personal_glossary.lookup.return_value=None
        self.s._cache_key.return_value="context-fixture"
        self.s._parse_srt_blocks.return_value=[("00:00:01,000 --> 00:00:02,000",[EN])]
        self.s.resume_store.read_batch.return_value=[EN]
        self.s._translate_batch_fast.return_value=[AR]
        self.assertIn(AR,run(self.s,"fixture","en"))
        self.s._translate_batch_fast.assert_called_once_with([EN],"en")
        self.s.resume_store.save_batch.assert_called_once()
        self.s.resume_store.save_batch.reset_mock()
        self.s._translate_batch_fast.return_value=[EN]
        with self.assertRaises(RuntimeError):
            run(self.s,"fixture","en")
        self.s.resume_store.save_batch.assert_not_called()


class ContextBoundaryTests(TestCase):
    def test_unfinished_sentence_still_groups_with_original_outer_timing(self):
        from subtitle_quality import context_groups
        cues=[("00:00:01,000 --> 00:00:02,000",["I know"]),
              ("00:00:02,100 --> 00:00:03,000",["what you mean."])]
        self.assertEqual(list(context_groups(cues)),[
            ("00:00:01,000 --> 00:00:03,000","I know what you mean.",2)])

    def test_multiline_dialogue_and_speaker_label_never_merge(self):
        from subtitle_quality import context_groups
        for first in (["I know","- We should go"],["Alice: I know"],
                      ["I know","Bob: I disagree"]):
            cues=[("00:00:01,000 --> 00:00:02,000",first),
                  ("00:00:02,100 --> 00:00:03,000",["what you mean."])]
            groups=list(context_groups(cues))
            self.assertEqual([g[0] for g in groups],[c[0] for c in cues])
            self.assertEqual([g[2] for g in groups],[1,1])

    def test_protected_phrase_on_either_side_preserves_each_timing(self):
        from subtitle_quality import context_groups
        cues=[("00:00:01,000 --> 00:00:02,000",["I know"]),
              ("00:00:02,100 --> 00:00:03,000",["what you mean."])]
        for text in ("I know","what you mean."):
            groups=list(context_groups(cues,protected=lambda value:value==text))
            self.assertEqual([g[0] for g in groups],[c[0] for c in cues])
            self.assertEqual([g[2] for g in groups],[1,1])

    def test_combined_approved_phrase_is_not_absorbed_into_third_cue(self):
        from subtitle_quality import context_groups
        cues=[("00:00:01,000 --> 00:00:02,000",["I have"]),
              ("00:00:02,100 --> 00:00:03,000",["your back"]),
              ("00:00:03,100 --> 00:00:04,000",["and we should go."])]
        self.assertEqual(list(context_groups(cues,protected=lambda t:t=="I have your back")),[
            ("00:00:01,000 --> 00:00:03,000","I have your back",2),
            (cues[2][0],"and we should go.",1)])
        # Ordinary unfinished phrases still use the existing context limits.
        self.assertEqual(list(context_groups(cues)),[
            ("00:00:01,000 --> 00:00:04,000","I have your back and we should go.",3)])

    def test_terminal_punctuation_with_nested_closing_marks(self):
        from subtitle_quality import context_groups
        for first in ('He said ("go!")','We left.))','I know.”]','He replied?\u2019'):
            with self.subTest(first=first):
                cues=[("00:00:01,000 --> 00:00:02,000",[first]),
                      ("00:00:02,100 --> 00:00:03,000",["and we should go."])]
                self.assertEqual(list(context_groups(cues)),
                                 [(timing,lines[0],1) for timing,lines in cues])

    def test_combined_protected_phrase_respects_disabled_and_overlap_boundaries(self):
        from subtitle_quality import context_groups
        cues=[("00:00:01,000 --> 00:00:02,000",["I have"]),
              ("00:00:01,900 --> 00:00:03,000",["your back"])]
        protected=Mock(side_effect=lambda t:t=="I have your back")
        for enabled in (True,False):
            self.assertEqual(list(context_groups(cues,enabled=enabled,protected=protected)),
                             [(timing,lines[0],1) for timing,lines in cues])
        self.assertNotIn("I have your back",[call.args[0] for call in protected.call_args_list])


class CombinedGlossaryIntegrationTests(TestCase):
    setUp = UnifiedTranslationBatchTests.setUp
    subtitle_runner = UnifiedTranslationBatchTests.subtitle_runner

    def test_combined_glossary_phrase_and_resume_keep_original_coverage(self):
        run=self.subtitle_runner()
        self.s.context_translation=True
        self.s.opus_batch_size=16
        self.s.use_glossary=True
        self.s._cache_key.return_value="combined-context-fixture"
        first, second, third = "I have", "your back", "and we should go."
        approved, arabic = "أنا إلى جانبك", "وعلينا أن نذهب."
        timings=["00:00:01,000 --> 00:00:02,000",
                 "00:00:02,100 --> 00:00:03,000",
                 "00:00:03,100 --> 00:00:04,000"]
        self.s._parse_srt_blocks.return_value=list(zip(timings,[[first],[second],[third]]))
        self.s.personal_glossary.lookup.side_effect=lambda t,l: approved if t==first+" "+second else None
        self.s.translation_memory.lookup_glossary.return_value=None
        self.s.resume_store.read_batch.return_value=["ترجمة قديمة",arabic]
        self.s._translate_batch_fast.return_value=[approved,arabic]
        output=run(self.s,"fixture","en")
        self.s._translate_batch_fast.assert_called_once_with([first+" "+second,third],"en")
        self.assertEqual(output.count("-->"),2)
        self.assertIn("00:00:01,000 --> 00:00:03,000\n"+approved,output)
        self.assertIn(timings[2]+"\n"+arabic,output)
        self.s.resume_store.save_batch.assert_called_once()
