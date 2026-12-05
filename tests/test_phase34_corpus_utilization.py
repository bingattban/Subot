"""Canonical exact matches, bounded lookup cache, and safe corpus expansion."""
import os
import sqlite3
import tempfile
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch
from opensubtitles_memory import SubtitleCorpus, CANONICAL_POLICY
from tools.build_opensubtitles import build
from corpus_setup import configured_scan_limit

def row(source, target, film):
    return source, target, f"en/2010/{film}/1.xml.gz\tar/2010/{film}/2.xml.gz\t0\t0"

class CorpusUtilizationTests(TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path=Path(temp.name)/"index.sqlite3"

    def make(self, rows, **options):
        with patch("tools.build_opensubtitles.rows",return_value=iter(rows)):
            build([("en","fixture.zip")],self.path,**options)
        corpus=SubtitleCorpus(self.path)
        self.addCleanup(corpus.close)
        return corpus

    def test_canonical_source_collects_equivalent_unicode_votes(self):
        target="هذا مقهى جميل."
        rows=[row("This is a café.",target,1),row("This is a cafe\u0301.",target,2),
              row("This is a café.",target,3)]
        c=self.make(rows,expanded=True,min_films=3,min_agreement=80)
        self.assertEqual(c.entries,1)
        self.assertEqual(c.lookup("This is a cafe\u0301.","en"),target)
        self.assertEqual(c.lookup("This is a café.","en"),target)
        self.assertIsNone(c.lookup("This is a cafe.","en"))
        self.assertIsNone(c.lookup("This is a café!","en"))
        self.assertIsNone(c.lookup("this is a café.","en"))
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT value FROM metadata WHERE key='policy'").fetchone()[0],CANONICAL_POLICY)

    def test_manual_index_retains_old_exact_key_policy(self):
        c=self.make([row("This is a cafe\u0301.","هذا مقهى جميل.",i) for i in range(1,4)])
        self.assertEqual(c.lookup("This is a cafe\u0301.","en"),"هذا مقهى جميل.")
        self.assertIsNone(c.lookup("This is a café.","en"))

    def test_canonical_conflicting_film_does_not_gain_extra_votes(self):
        rows=[row("This is a café.","هذا مقهى جميل.",i) for i in range(1,4)]
        rows.append(row("This is a cafe\u0301.","هذا مكان آخر.",1))
        with self.assertRaises(ValueError):
            self.make(rows,expanded=True,min_agreement=80)

    def test_cache_positive_negative_and_bounded_eviction(self):
        c=self.make([row("We must leave now.","علينا أن نغادر.",i) for i in range(1,4)])
        statements=[]
        c._db.set_trace_callback(statements.append)
        with patch("opensubtitles_memory.LOOKUP_CACHE_SIZE",2):
            self.assertEqual(c.lookup("We must leave now.","en"),"علينا أن نغادر.")
            self.assertEqual(c.lookup("We must leave now.","en"),"علينا أن نغادر.")
            self.assertIsNone(c.lookup("not found","en"))
            self.assertIsNone(c.lookup("not found","en"))
            self.assertEqual(len(statements),2)
            self.assertEqual(c.hits,2)
            self.assertIsNone(c.lookup("third","en"))
            self.assertEqual(len(c._cache),2)
            self.assertEqual(c.lookup("We must leave now.","en"),"علينا أن نغادر.")
            self.assertEqual(len(statements),4)
        c.close()
        self.assertEqual(len(c._cache),0)
        self.assertIsNone(c.lookup("We must leave now.","en"))

    def test_scan_limit_is_bounded_and_optional(self):
        with patch.dict(os.environ,{},clear=True):
            self.assertEqual(configured_scan_limit(),30_000_000)
            for value,expected in (("60000000",60_000_000),("1000000",1_000_000),
                                   ("0",30_000_000),("999999999",30_000_000),("invalid",30_000_000)):
                with patch.dict(os.environ,{"OPENSUBTITLES_MAX_ROWS":value}):
                    self.assertEqual(configured_scan_limit(),expected)

    def test_guard_abort_during_upgrade_preserves_database(self):
        initial=[row("We must leave now.","علينا أن نغادر.",i) for i in range(1,4)]
        c=self.make(initial)
        c.close()
        original=self.path.read_bytes()
        rows=[row(f"We must leave place {i}.","علينا أن نغادر.",j)
              for i in range(4000) for j in range(1,4)]
        calls=[]
        def guard():
            calls.append(1)
            # Two scan checks, one before aggregation, then the SQLite
            # progress callback. Interrupt inside the SQL query itself.
            if len(calls)>=4:
                raise InterruptedError("stop")
        with self.assertRaises(InterruptedError):
            self.make(rows,guard=guard)
        self.assertEqual(len(calls),4)
        self.assertEqual(self.path.read_bytes(),original)
