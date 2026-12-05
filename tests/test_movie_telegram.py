import ast
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, Mock, patch
import os
from movie_telegram import MovieTelegram, movie_search_enabled
from movie_metadata import MovieChoice, MovieMatches
from providers import MovieIdentity, normalize_language, ProviderError

ROOT=Path(__file__).resolve().parents[1]
CHOICE=MovieChoice(42,"Example","Example",2010)
OTHER=MovieChoice(43,"Example","Example",2010)
MATCH=MovieMatches((CHOICE,),CHOICE,False)
AMBIG=MovieMatches((CHOICE,OTHER),None,False)
MOVIE=MovieIdentity("Example",2010,42,"tt1234567")
DATA=b"1\n00:00:01,000 --> 00:00:02,000\nHello\n"

def update(user=1, chat=1, text="Example 2010", chat_type="private"):
    message=NS(text=text,reply_text=AsyncMock(),reply_document=AsyncMock())
    return NS(message=message,effective_chat=NS(id=chat,type=chat_type),
              effective_user=NS(id=user),callback_query=None)

class IntegrationTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.s=Mock()
        self.s.search_movies.return_value=MATCH
        self.s.resolve_movie.return_value=MOVIE
        self.s.find_subtitle.return_value=NS(
            selected=NS(language=normalize_language("en"),provider=NS(key="subdl"),
                        candidate=NS(release="WEB-DL",upstream_source="")),
            data=DATA,incomplete=False)
        self.now=0
        self.bot=MovieTelegram(self.s,clock=lambda:self.now)
        self.env=patch.dict(os.environ,{"MOVIE_SEARCH_ENABLED":"1"})
        self.env.start()
        self.addCleanup(self.env.stop)

    async def test_stage_logging_no_title_or_raw_error(self):
        u=update(text="Private Test Title 2010")
        with self.assertLogs("movie_telegram", level="INFO") as logs:
            await self.bot.handle(u,None)
        output="\n".join(logs.output)
        for stage in ("metadata_search", "resolve", "subtitle_search", "delivery"):
            self.assertIn("stage="+stage,output)
        self.assertIn("outcome=ok bytes=",output)
        self.assertNotIn("Private Test Title",output)
        self.s.search_movies.side_effect=ProviderError("private-secret-message")
        with self.assertLogs("movie_telegram",level="INFO") as errors:
            await self.bot.handle(u,None)
        self.assertIn("outcome=failed_or_cancelled", "\n".join(errors.output))
        self.assertNotIn("private-secret-message","\n".join(errors.output))

    async def test_original_file_and_language_caption(self):
        u=update()
        sent=[]
        async def send(**kw):
            sent.append((kw["document"].read(),kw["filename"],kw["caption"]))
        u.message.reply_document.side_effect=send
        await self.bot.handle(u,None)
        self.assertEqual(sent[0][0],DATA)
        self.assertTrue(sent[0][1].endswith("[en].srt"))
        for value in ("English","WEB-DL","subdl","Example","2010"):
            self.assertIn(value,sent[0][2])
        self.s.find_subtitle.assert_called_once_with(MOVIE)

    async def test_arabic_ready_made_is_not_translated(self):
        self.s.find_subtitle.return_value.selected.language=normalize_language("ar")
        u=update()
        await self.bot.handle(u,None)
        self.assertIn("[ar].srt",u.message.reply_document.call_args.kwargs["filename"])

    async def test_no_result_and_partial(self):
        u=update()
        self.s.find_subtitle.return_value=None
        await self.bot.handle(u,None)
        u.message.reply_document.assert_not_awaited()
        self.assertIn("المصادر المفعلة",u.message.reply_text.call_args.args[0])

    async def test_provider_error_safe(self):
        u=update()
        self.s.search_movies.side_effect=ProviderError("synthetic-secret")
        await self.bot.handle(u,None)
        self.assertNotIn("synthetic-secret",str(u.message.reply_text.call_args_list))
        u.message.reply_document.assert_not_awaited()
        self.assertFalse(self.bot._active)

    async def test_group_movie_search_does_not_call_apis(self):
        await self.bot.handle(update(chat_type="group"),None)
        self.s.search_movies.assert_not_called()

    async def _selection(self):
        self.s.search_movies.return_value=AMBIG
        u=update()
        await self.bot.handle(u,None)
        markup=u.message.reply_text.call_args.kwargs["reply_markup"]
        data=markup.inline_keyboard[0][0].callback_data
        self.assertLessEqual(len(data.encode()),64)
        self.s.find_subtitle.assert_not_called()
        return data

    def callback(self,data,user=1,chat=1):
        u=update(user,chat)
        u.callback_query=NS(data=data,message=u.message,answer=AsyncMock())
        return u

    async def test_selection_owner_and_replay(self):
        data=await self._selection()
        wrong=self.callback(data,user=2)
        await self.bot.choose(wrong,None)
        self.s.resolve_movie.assert_not_called()
        good=self.callback(data)
        await self.bot.choose(good,None)
        self.s.resolve_movie.assert_called_once_with(AMBIG,42)
        await self.bot.choose(good,None)
        self.assertEqual(self.s.resolve_movie.call_count,1)

    async def test_failed_choice_can_be_retried(self):
        data=await self._selection()
        original=self.s.find_subtitle.return_value
        self.s.find_subtitle.side_effect=[ProviderError("secret"),original]
        await self.bot.choose(self.callback(data),None)
        self.now=200
        good=self.callback(data)
        await self.bot.choose(good,None)
        good.message.reply_document.assert_awaited_once()
        await self.bot.choose(self.callback(data),None)
        self.assertEqual(self.s.find_subtitle.call_count,2)

    async def test_empty_choice_allows_other_film(self):
        data=await self._selection()
        self.s.find_subtitle.return_value=None
        await self.bot.choose(self.callback(data),None)
        await self.bot.choose(self.callback(data.rsplit(":",1)[0]+":43"),None)
        self.assertEqual(self.s.resolve_movie.call_args.args,(AMBIG,43))

    async def test_selection_expired(self):
        data=await self._selection()
        self.now=301
        await self.bot.choose(self.callback(data),None)
        self.s.resolve_movie.assert_not_called()

    async def test_selection_unknown_id_and_other_chat(self):
        data=await self._selection()
        await self.bot.choose(self.callback(data.rsplit(":",1)[0]+":999"),None)
        await self.bot.choose(self.callback(data,chat=2),None)
        self.s.resolve_movie.assert_not_called()

    async def test_selection_replaced_by_new_search(self):
        old=await self._selection()
        new=await self._selection()
        self.assertNotEqual(old,new)
        await self.bot.choose(self.callback(old),None)
        self.s.resolve_movie.assert_not_called()

    async def test_disabled_selection(self):
        data=await self._selection()
        with patch.dict(os.environ,{"MOVIE_SEARCH_ENABLED":"0"}):
            await self.bot.choose(self.callback(data),None)
        self.s.resolve_movie.assert_not_called()

    async def test_busy_does_not_start_another_search(self):
        self.bot._active.add((1,1))
        await self.bot.handle(update(),None)
        self.s.search_movies.assert_not_called()

    async def test_incomplete_warning(self):
        self.s.find_subtitle.return_value.incomplete=True
        u=update()
        await self.bot.handle(u,None)
        self.assertIn("لم يكتمل",u.message.reply_document.call_args.kwargs["caption"])

class RoutingTests(IsolatedAsyncioTestCase):
    async def test_real_handler_routes_without_loading_models(self):
        # Compile the actual handler only, preserving its real routing logic.
        tree=ast.parse((ROOT/"handlers.py").read_text())
        node=next(n for n in tree.body if isinstance(n,ast.AsyncFunctionDef) and n.name=="handle_message")
        code=compile(ast.Module(body=[node],type_ignores=[]),"<handler>","exec")
        original=AsyncMock()
        registry=Mock()
        env={"Update":object,"ContextTypes":NS(DEFAULT_TYPE=object),"_handle_job":original,
             "job_registry":registry,"_resume_owner":lambda u:"1:1"}
        exec(code,env)
        handler=env["handle_message"]
        url="https://example.com/video?x=a%2Fb&sig=abc"
        with patch("movie_telegram.movie_telegram.handle",new_callable=AsyncMock) as search:
            with patch.dict(os.environ,{"MOVIE_SEARCH_ENABLED":"1"}):
                await handler(update(text=url),None)
                self.assertEqual(original.call_args.args[1:3],(url,None))
                await handler(update(text="movie "+url),None)
                self.assertEqual(original.call_args.args[1:3],(url,None))
                await handler(update(text="/resume"),None,resume_url=url)
                self.assertEqual(original.call_args.args[1:3],(url,url))
                await handler(update(),None)
                search.assert_awaited_once()
                self.assertEqual(original.call_count,3)
            with patch.dict(os.environ,{"MOVIE_SEARCH_ENABLED":"0"}):
                await handler(update(text=url),None)
                self.assertEqual(original.call_count,4)
                self.assertEqual(search.call_count,1)

    async def test_disabled_by_default(self):
        with patch.dict(os.environ,{},clear=True):
            self.assertFalse(movie_search_enabled())
