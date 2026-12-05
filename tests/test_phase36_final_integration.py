"""Final offline integration using real adapters and output writers.
Inference and remote HTTP are synthetic; no live services are contacted.
"""
import ast
import os
import re
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
from typing import Dict,List,Tuple
from unittest import TestCase,IsolatedAsyncioTestCase
from unittest.mock import Mock,AsyncMock,patch
from movie_metadata import CombinedMovieResolver,OMDbResolver,TMDBResolver,MovieChoice,MovieMatches
from movie_search_service import MovieSearchService,EMPTY_TTL
from movie_search_cache import BoundedCache
from movie_telegram import MovieTelegram
from providers import MovieIdentity,ProviderRegistry,ProviderError
from subtitle_providers import SubdlProvider,SubSourceProvider,WyzieProvider,OpenSubtitlesProvider,PodnapisiProvider
from subtitle_download import validate_srt
from subtitle_quality import timing_parts
from long_audio import LongAudio
from video_duration import require_duration,VideoDurationError,MAX_VIDEO_SECONDS
from tools.publish_space import load_sources,MANAGED,PRIVATE
from test_explicit_argos_pivot import service_class,FR,EN,AR
from threading import RLock,local

ROOT=Path(__file__).resolve().parents[1]
ROW={"Title":"Example","Year":"2010","Type":"movie","imdbID":"tt1234567"}
DETAIL={"id":42,"title":"Example","original_title":"Example","release_date":"2010-01-01","imdb_id":"tt1234567"}
AR_SRT="1\n00:00:00,100 --> 00:00:00,500\nمرحبا بالعالم\n".encode()

class FinalMetadataTests(TestCase):
    def test_imdb_only_cache_expires_and_recovers_tmdb(self):
        now=[0]
        tm=Mock()
        tm.configured.return_value=True
        tm._request.side_effect=[ProviderError("offline"),{"movie_results":[DETAIL]}]
        tm.resolve.return_value=MovieIdentity("Example",2010,42,"tt1234567")
        om=OMDbResolver("synthetic",Mock(return_value=dict(ROW,Response="True")))
        choice=MovieChoice(None,"Example","Example",2010,"tt1234567")
        matches=MovieMatches((choice,),choice,False)
        service=MovieSearchService(CombinedMovieResolver(tm,om),Mock(),BoundedCache(clock=lambda:now[0]))
        self.assertIsNone(service.resolve_movie(matches).tmdb_id)
        now[0]=EMPTY_TTL-1
        self.assertIsNone(service.resolve_movie(matches).tmdb_id)
        self.assertEqual(tm._request.call_count,1)
        now[0]=EMPTY_TTL
        self.assertEqual(service.resolve_movie(matches).tmdb_id,42)
        self.assertEqual(tm._request.call_count,2)

    def test_all_managed_runtime_files_and_private_exclusions(self):
        sources=load_sources(ROOT)
        self.assertEqual(set(sources),set(MANAGED))
        self.assertFalse(set(PRIVATE)&set(sources))
        for path in ("movie_metadata.py","long_audio.py","runtime_safety.py",
                     "opensubtitles_memory.py","subtitle_service.py","space_app.py"):
            self.assertIn(path,sources)

class FinalMovieTests(IsolatedAsyncioTestCase):
    async def test_omdb_to_five_sources_to_original_arabic_delivery(self):
        tm=TMDBResolver("synthetic","",transport=lambda *a: {"results":[],"total_pages":0} if a[0]=="/3/search/movie" else {"movie_results":[DETAIL]} if a[0].startswith("/3/find/") else DETAIL)
        om=OMDbResolver("synthetic",lambda p:dict(ROW,Response="True") if "i" in p else {"Response":"True","Search":[ROW],"totalResults":"1"})
        dl=SubdlProvider("synthetic",Mock(return_value={"status":True,"results":[{"tmdb_id":42,"imdb_id":"tt1234567","year":2010,"type":"movie"}],"subtitles":[{"language":"EN","url":"/subtitle/a.zip"}]}),Mock())
        ss=SubSourceProvider("synthetic",Mock(side_effect=[{"data":[{"movieId":9,"imdbId":"tt1234567","releaseYear":2010,"type":"movie"}]},
            {"data":[{"subtitleId":15,"movieId":9,"language":"French"}],"pagination":{"totalPages":1}}]),Mock())
        wy=WyzieProvider("synthetic",Mock(return_value=[{"id":"1","source":"charlie","language":"de","media":"Example","format":"srt","ai":False}]),False,Mock())
        os_row={"attributes":{"language":"en","feature_details":{"feature_type":"Movie","imdb_id":1234567,"tmdb_id":42,"year":2010},"files":[{"file_id":17}]}}
        with patch.dict(os.environ,{"OPENSUBTITLES_ENABLED":"1"}):
            os_provider=OpenSubtitlesProvider("synthetic","user","password",Mock(side_effect=[{"token":"synthetic.jwt"},{"data":[os_row],"total_pages":1},{"data":[os_row],"total_pages":1}]),Mock())
        pod=PodnapisiProvider(True,Mock(return_value={"data":[{"id":"p1","language":"ar","movie":{"title":"Example","year":2010,"type":"movie"},"flags":[]}],"page":1,"all_pages":1}),Mock(return_value=AR_SRT))
        service=MovieSearchService(CombinedMovieResolver(tm,om),ProviderRegistry([dl,ss,wy,os_provider,pod]))
        bot=MovieTelegram(service)
        msg=NS(text="Example 2010",reply_text=AsyncMock(),reply_document=AsyncMock())
        update=NS(message=msg,effective_chat=NS(id=1,type="private"),effective_user=NS(id=1))
        delivered=[]
        async def capture(**kw):
            delivered.append((kw["document"].read(),kw["filename"],kw["caption"]))
        msg.reply_document.side_effect=capture
        with patch.dict(os.environ,{"MOVIE_SEARCH_ENABLED":"1"}):
            await bot.handle(update,None)
        self.assertEqual(len(delivered),1)
        self.assertEqual(delivered[0][0],validate_srt(AR_SRT,"ar"))
        self.assertTrue(delivered[0][1].endswith("[ar].srt"))
        self.assertIn("podnapisi",delivered[0][2])
        for provider in (dl,ss,wy,os_provider,pod):
            self.assertGreater(provider._transport.call_count,0)
        for provider in (dl,ss,wy,os_provider):
            provider._download_transport.assert_not_called()

class FinalAudioTests(TestCase):
    def test_chunk_recovery_pivot_and_three_file_formats(self):
        cls,env=service_class()
        svc=cls()
        svc._normalize_lang=lambda x:x
        svc._argos_lock=RLock()
        svc._translator_local=local()
        svc._ready_routes={}
        svc.local_argos_path=""
        svc._local_argos_installed=False
        svc._opus_fallback=False
        svc._available_packages=[]
        svc._install_argos_package=Mock(return_value=False)
        svc.opus=Mock()
        svc.opus.supports.return_value=True
        svc.opus.translate_batch.return_value=[AR]
        first=Mock()
        first.to_lang=NS(code="en")
        first.translate.return_value=EN
        env["argostranslate"].translate.get_installed_languages.return_value=[
            NS(code="fr",translations_from=[first],get_translation=lambda _:None),
            NS(code="en",translations_from=[],get_translation=lambda _:None)]
        tree=ast.parse((ROOT/"subtitle_service.py").read_text(encoding="utf-8"))
        service=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=="SubtitleService")
        names={"_format_timestamp","_normalize_srt","_parse_srt_blocks","_generate_output_formats","_convert_srt_to_vtt","_extract_text_only"}
        funcs=[n for n in service.body if isinstance(n,ast.FunctionDef) and n.name in names]
        scope={"Path":Path,"os":os,"re":re,"Dict":Dict,"List":List,"Tuple":Tuple,"timing_parts":timing_parts}
        exec(compile(ast.Module(body=funcs,type_ignores=[]),"<format-methods>","exec"),scope)
        for name in names:
            setattr(cls,name,scope[name])
        with TemporaryDirectory() as tmp:
            root=Path(tmp)
            svc._new_temp_dir=lambda _:root
            audio=root/"audio.wav"
            audio.write_bytes(b"synthetic")
            def result():
                return iter([NS(start=.1,end=.5,text=FR)]),NS(language="fr")
            gpu,cpu=Mock(),Mock()
            gpu.transcribe.side_effect=[result(),RuntimeError("offline"),result()]
            cpu.transcribe.return_value=result()
            decoder=LongAudio(root/"checkpoints",chunk_seconds=1)
            def run():
                return decoder.transcribe(gpu,audio,3,"gpu",{"beam_size":5},lambda x:x,svc._format_timestamp,
                    fallback_factory=lambda:cpu,fallback_profile="cpu",fallback_options={"vad_filter":True})
            with patch("long_audio.extract_chunk",side_effect=lambda *a:a[-1]):
                raw,lang,duration,mixed=run()
                self.assertTrue(mixed)
                self.assertEqual((lang,duration),("fr",3))
                gpu.transcribe.assert_called()
                self.assertEqual(gpu.transcribe.call_count,3)
                cpu.transcribe.assert_called_once()
                gpu.reset_mock()
                cpu.reset_mock()
                self.assertEqual(run(),(raw,lang,duration,mixed))
                gpu.transcribe.assert_not_called()
                cpu.transcribe.assert_not_called()
            blocks=svc._parse_srt_blocks(raw)
            translated="\n\n".join(f"{i}\n{timing}\n{svc._translate_argos(' '.join(lines),lang)}" for i,(timing,lines) in enumerate(blocks,1))
            outputs=svc._generate_output_formats(translated)
            self.assertEqual(set(outputs),{"srt","vtt","txt"})
            srt=Path(outputs["srt"]).read_text()
            self.assertEqual([timing for timing,_ in svc._parse_srt_blocks(srt)],[timing for timing,_ in blocks])
            self.assertEqual(srt.count(AR),3)
            self.assertTrue(Path(outputs["vtt"]).read_text().startswith("WEBVTT\n"))
            self.assertIn("00:00:02.100 --> 00:00:02.500",Path(outputs["vtt"]).read_text())
            self.assertEqual(Path(outputs["txt"]).read_text().splitlines(),[AR]*3)

    def test_five_hour_boundary(self):
        self.assertEqual(require_duration(MAX_VIDEO_SECONDS),18000)
        with self.assertRaises(VideoDurationError):
            require_duration(MAX_VIDEO_SECONDS+.001)
