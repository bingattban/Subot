"""Synthetic corpus upgrade and cross-film agreement tests."""
import tempfile
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch
from tools.build_opensubtitles import build
from opensubtitles_memory import SubtitleCorpus
from corpus_setup import CorpusSetup

def rows(votes):
    for target, film in votes:
        yield "We must leave now.", target, f"en/2010/{film}/1.xml.gz\tar/2010/{film}/2.xml.gz\t0\t0"

class ExpandedCorpusTests(TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"index.sqlite3"

    def build(self,votes,**kwargs):
        with patch("tools.build_opensubtitles.rows",return_value=iter(rows(votes))):
            return build([("en","synthetic.zip")],self.path,**kwargs)

    def test_strong_majority_and_distinct_film_support(self):
        votes=[("يجب أن نغادر الآن.", i) for i in range(1,10)]+[("انتظر قليلاً.",10)]
        self.build(votes,min_films=5,min_agreement=90)
        corpus=SubtitleCorpus(self.path)
        self.addCleanup(corpus.close)
        self.assertEqual(corpus.entries,1)
        self.assertEqual(corpus.lookup("We must leave now.","en"),"يجب أن نغادر الآن.")

    def test_conflicting_film_cannot_vote_twice(self):
        votes=[("يجب أن نغادر الآن.", i) for i in range(1,6)]
        votes += [("انتظر قليلاً.",1)]*20
        with self.assertRaises(ValueError):
            self.build(votes,min_films=5,min_agreement=90)

    def test_smaller_upgrade_preserves_existing_database(self):
        votes=[("يجب أن نغادر الآن.", i) for i in range(1,6)]
        self.build(votes)
        before=self.path.read_bytes()
        with self.assertRaises(ValueError):
            self.build(votes,min_indexed=2)
        self.assertEqual(self.path.read_bytes(),before)

    def test_manual_mode_preserves_existing_small_index(self):
        self.build([("يجب أن نغادر الآن.",i) for i in range(1,6)])
        setup=CorpusSetup(self.path,automatic=False)
        setup._run()
        self.assertEqual(setup.status()["state"],"ready")
        self.assertEqual(setup.status()["entries"],1)

    def test_automatic_upgrade_defaults_and_failure_preserve_index(self):
        self.build([("يجب أن نغادر الآن.",i) for i in range(1,6)])
        setup=CorpusSetup(self.path,max_attempts=1,reserve_bytes=0)
        self.assertEqual(setup.max_rows,30_000_000)
        self.assertEqual(setup.max_entries,500_000)
        with patch("corpus_setup.download",side_effect=OSError("synthetic")):
            setup._run()
        self.assertTrue(setup.status()["upgrade_failed"])
        self.assertEqual(setup.status()["entries"],1)
