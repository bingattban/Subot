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

class CorpusVotingDiagnosticsTests(TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"votes.sqlite3"

    def test_distinct_rejection_counts_and_capacity(self):
        def row(source,target,film):
            return source,target,f"en/2010/{film}/1.xml.gz\tar/2010/{film}/2.xml.gz\t0\t0"
        rows=[]
        for source, votes in (
            ("We must leave now.",[("علينا المغادرة.",i) for i in range(1,7)]),
            ("We should go home.",[("لنذهب للمنزل.",i) for i in range(1,4)]),
            ("We can wait here.",[("يمكننا الانتظار.",1),("يمكننا الانتظار.",2)]),
            ("We need some help.",[("نحتاج مساعدة.",1),("نحتاج مساعدة.",2),("انتظر هنا.",3)]),
            ("We will meet later.",[("سنلتقي لاحقاً.",i) for i in range(1,4)]+[("لنلتق الآن.",4)]),
            ("We must stay here.",[("علينا البقاء.",1),("علينا البقاء.",2),("علينا البقاء.",3),("لنغادر.",1)])):
            rows.extend(row(source,target,film) for target,film in votes)
        with patch("tools.build_opensubtitles.rows",return_value=iter(rows)):
            stats=build([("en","fixture.zip")],self.path,max_entries=1,min_agreement=80,expanded=True)
        expected={"unique_sources":6,"few_films":1,"few_votes":2,"agreement":1,
                  "qualified":2,"capacity_excluded":1,"ambiguous_sources":1}
        self.assertEqual(stats["en"]["voting"],expected)
        corpus=SubtitleCorpus(self.path)
        self.addCleanup(corpus.close)
        self.assertEqual(corpus.voting,expected)
        self.assertEqual(corpus.entries,1)
        self.assertEqual(corpus.lookup("We must leave now.","en"),"علينا المغادرة.")
        setup=CorpusSetup(self.path,automatic=False)
        setup._run()
        self.assertEqual(setup.status()["voting"],expected)
        report="\n".join(render_corpus_counts(NS(subtitle_corpus=corpus),setup.status()))
        self.assertIn("العبارات المصدرية الفريدة: 6",report)
        self.assertIn("مستبعدة بسبب حد السعة: 1",report)

    def test_invalid_voting_metadata_is_not_displayed(self):
        rows=[("We must leave now.","علينا المغادرة.",f"en/2010/{i}/1.xml.gz\tar/2010/{i}/2.xml.gz\t0\t0") for i in range(1,4)]
        with patch("tools.build_opensubtitles.rows",return_value=iter(rows)):
            build([("en","fixture.zip")],self.path)
        import json
        with sqlite3.connect(self.path) as db:
            stats=json.loads(db.execute("SELECT value FROM metadata WHERE key='statistics'").fetchone()[0])
            stats["en"]["voting"]["unique_sources"]=999
            db.execute("UPDATE metadata SET value=? WHERE key='statistics'",(json.dumps(stats),))
        corpus=SubtitleCorpus(self.path)
        self.addCleanup(corpus.close)
        self.assertEqual(corpus.entries,1)
        self.assertIsNone(corpus.voting)
