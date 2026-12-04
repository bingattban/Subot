"""Verify corpus counts using real synthetic SQLite data, not configured limits."""
import sqlite3
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import TestCase
from unittest.mock import patch, Mock
from tools.build_opensubtitles import build
from opensubtitles_memory import SubtitleCorpus
from corpus_setup import CorpusSetup
from runtime_diagnostics import render_corpus_counts

class CorpusReportTests(TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"index.sqlite3"

    def make(self, progress=None):
        rows=[("We must leave now.","علينا أن نغادر الآن.",f"en/2010/{i}/1.xml.gz\tar/2010/{i}/2.xml.gz\t0\t0") for i in range(1,6)]
        rows.append(("x","لا","bad"))
        with patch("tools.build_opensubtitles.rows",return_value=iter(rows)):
            build([("en","fixture.zip")],self.path,progress=progress)

    def test_real_count_and_progress(self):
        progress=Mock()
        self.make(progress)
        corpus=SubtitleCorpus(self.path)
        self.addCleanup(corpus.close)
        self.assertEqual((corpus.entries,corpus.scanned,corpus.eligible),(1,6,5))
        self.assertEqual(progress.call_args.args,("en",6,5))
        setup=CorpusSetup(self.path,automatic=False)
        setup._run()
        self.assertEqual(setup.status()["entries"],1)
        self.assertEqual(setup.status()["scanned"],6)
        msg="\n".join(render_corpus_counts(NS(subtitle_corpus=corpus),setup.status()))
        self.assertIn("النشط فعلياً: 1",msg)
        self.assertIn("ليس عدداً فعلياً): 500,000",msg)
        self.assertIn("المقروءة: 6",msg)

    def test_inconsistent_metadata_does_not_override_actual_count(self):
        self.make()
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE metadata SET value=? WHERE key='statistics'",('{"en":{"scanned":500000,"eligible":500000,"indexed":500000}}',))
        corpus=SubtitleCorpus(self.path)
        self.addCleanup(corpus.close)
        self.assertEqual(corpus.entries,1)
        self.assertIsNone(corpus.scanned)
        self.assertIsNone(corpus.eligible)

    def test_ready_not_active_yet_and_failed_upgrade(self):
        service=NS(subtitle_corpus=NS(entries=116))
        msg="\n".join(render_corpus_counts(service,{"state":"ready","entries":200,"max_entries":500000}))
        self.assertIn("النشط فعلياً: 116",msg)
        self.assertIn("العبارات في آخر فهرس محلي: 200",msg)
        self.assertIn("مهمة الفيديو التالية",msg)
        msg="\n".join(render_corpus_counts(service,{"state":"ready","entries":116,"upgrade_failed":True}))
        self.assertIn("فشلت الترقية",msg)

    def test_unknown_counts_never_print_raw_payload(self):
        msg="\n".join(render_corpus_counts(NS(subtitle_corpus=NS(entries="secret")),{"entries":None,"max_entries":True,"state":"indexing","scanned":"secret"}))
        self.assertNotIn("secret",msg)
        self.assertIn("غير متاح",msg)
