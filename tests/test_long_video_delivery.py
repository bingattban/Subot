import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from long_video_delivery import build_parts, enabled, valid_consent, KINDS
from resume_store import ResumeStore
from video_duration import MAX_VIDEO_SECONDS

ID="a"*64
URL="https://example.com/video"
OWNER="1:2"
SECONDS=MAX_VIDEO_SECONDS+60


class LongDeliveryTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.path=self.root/"out.srt"
        self.path.write_text("1\n00:00:01,000 --> 00:00:02,000\n"+"أ"*30+"\n\n"
                             "2\n05:00:01,000 --> 05:00:02,000\n"+"ب"*30+"\n",encoding="utf-8")

    def test_opt_in_and_confirmation_bounds(self):
        self.assertFalse(enabled({}))
        self.assertTrue(enabled({"SUBOT_LONG_VIDEO_ENABLED":"1"}))
        self.assertTrue(valid_consent(ID,SECONDS))
        for duration in (None,True,float("nan"),18000,86401):
            self.assertFalse(valid_consent(ID,duration))
        self.assertFalse(valid_consent("wrong",SECONDS))

    def test_split_preserves_global_times_and_text(self):
        parts=build_parts(self.path,limit=128)
        self.assertEqual([(p,k) for p,k,_ in parts],[(p,k) for p in (1,2) for k in KINDS])
        self.assertTrue(all(len(blob)<=128 for _,_,blob in parts))
        self.assertIn(b"05:00:01,000",parts[3][2])
        self.assertIn(b"05:00:01.000",parts[4][2])
        self.assertIn(b"05:00:01,000",parts[5][2])
        self.assertIn(("ب"*30).encode(),parts[5][2])

    def test_invalid_or_oversized_cue_rejected(self):
        self.path.write_text("1\n00:00:02,000 --> 00:00:01,000\ninvalid\n")
        with self.assertRaises(ValueError):
            build_parts(self.path,limit=128)
        self.path.write_text("1\n00:00:00,000 --> 00:00:01,000\n"+"x"*200+"\n")
        with self.assertRaises(ValueError):
            build_parts(self.path,limit=128)

    def test_durable_owner_bound_resume_and_acknowledgement(self):
        db=self.root/"resume.sqlite3"
        store=ResumeStore(db)
        key=store.begin_long(OWNER,URL,ID,SECONDS,"movie")
        self.assertIsNotNone(key)
        self.assertIsNone(store.read_long(key,"1:3"))
        self.assertFalse(store.save_long_parts(key,"1:3",build_parts(self.path,limit=128)))
        self.assertEqual(store.read_long(key,OWNER)[-1],0)
        parts=build_parts(self.path,limit=128)
        self.assertTrue(store.save_long_parts(key,OWNER,parts))
        self.assertFalse(store.save_long_parts(key,OWNER,parts))
        self.assertFalse(store.finish_long(key,OWNER))
        self.assertTrue(store.mark_long_sent(key,OWNER,1,"srt"))
        store=ResumeStore(db)
        self.assertEqual(store.latest_long(OWNER)[0],key)
        self.assertEqual(store.long_part(key,OWNER,1,"srt"),(parts[0][2],True))
        self.assertIsNone(store.long_part(key,"1:3",1,"srt"))
        self.assertFalse(store.mark_long_sent(key,"1:3",1,"vtt"))
        for part,kind,_ in parts:
            self.assertTrue(store.mark_long_sent(key,OWNER,part,kind))
        self.assertTrue(store.finish_long(key,OWNER))
        self.assertIsNone(store.latest_long(OWNER))
        self.assertIsNone(store.long_part(key,OWNER,1,"srt"))

    def test_expiry_corruption_and_ordinary_job_priority(self):
        store=ResumeStore(self.root/"resume.sqlite3",ttl=10)
        with patch("resume_store.time.time",return_value=100):
            key=store.begin_long(OWNER,URL,ID,SECONDS,"movie")
            self.assertTrue(store.save_long_parts(key,OWNER,build_parts(self.path,limit=128)))
        with patch("resume_store.time.time",return_value=101):
            store.begin(OWNER,URL)
            self.assertIsNone(store.latest_long(OWNER))
            self.assertEqual(store.latest(OWNER),URL)
            with store._db() as db:
                db.execute("UPDATE long_parts SET payload=? WHERE job=? AND part=1 AND kind='srt'",(b"corrupt",key))
            self.assertIsNone(store.long_part(key,OWNER,1,"srt"))
        with patch("resume_store.time.time",return_value=120):
            store.purge()
            self.assertIsNone(store.read_long(key,OWNER))
            with store._db() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM long_parts").fetchone()[0],0)

    def test_manifest(self):
        from runtime_safety import FINGERPRINT_FILES
        from tools.publish_space import MANAGED, PRIVATE
        self.assertEqual(FINGERPRINT_FILES.count("long_video_delivery.py"),1)
        self.assertEqual(MANAGED.count("long_video_delivery.py"),1)
        self.assertFalse(set(MANAGED)&set(PRIVATE))


if __name__=="__main__":
    unittest.main()


class HandlerLongDeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_resume_sends_only_unacknowledged_parts(self):
        import ast
        import asyncio
        import io
        import logging
        import secrets
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, Mock
        tree=ast.parse((Path(__file__).resolve().parents[1]/"handlers.py").read_text())
        method=next(n for n in tree.body if isinstance(n,ast.AsyncFunctionDef)
                    and n.name=="_run_confirmed_long")
        with tempfile.TemporaryDirectory() as temp:
            store=ResumeStore(Path(temp)/"resume.sqlite3")
            key=store.begin_long(OWNER,URL,ID,SECONDS,"movie")
            parts=tuple((1,kind,b"content") for kind in KINDS)
            self.assertTrue(store.save_long_parts(key,OWNER,parts))
            self.assertTrue(store.mark_long_sent(key,OWNER,1,"srt"))
            async def run(func,*args,**kwargs):
                return func(*args,**kwargs)
            service=SimpleNamespace(resume_store=store,begin_job=Mock(return_value="token"),
                        end_job=Mock(),cleanup=Mock(),generate_confirmed_long_video_from_url=Mock())
            registry=Mock()
            message=SimpleNamespace(reply_text=AsyncMock(),reply_document=AsyncMock())
            env=dict(long_video_enabled=lambda:True,callback_owner=lambda u:(1,2),
                     _resume_owner=lambda u:OWNER,valid_consent=valid_consent,
                     job_registry=registry,job_semaphore=asyncio.Semaphore(1),
                     subtitle_service=service,_run_service=run,_safe_edit=AsyncMock(),
                     logger=logging.getLogger(__name__),secrets=secrets,io=io,KINDS=KINDS)
            exec(compile(ast.Module(body=[method],type_ignores=[]),"<long-handler>","exec"),env)
            await env[method.name](SimpleNamespace(message=message),key=key)
            self.assertEqual([call.kwargs["filename"] for call in message.reply_document.await_args_list],
                             ["movie.vtt","movie.txt"])
            service.generate_confirmed_long_video_from_url.assert_not_called()
            self.assertIsNone(store.read_long(key,OWNER))
            service.end_job.assert_called_once_with("token")
