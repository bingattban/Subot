"""Expanded corpus consensus; no fuzzy matching or invented target text."""
import tempfile
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch
from tools.build_opensubtitles import build
from opensubtitles_memory import SubtitleCorpus

def row(source,target,film):
    return source,target,f"en/2010/{film}/1.xml.gz\tar/2010/{film}/2.xml.gz\t0\t0"

class CorpusExpansionPolicyTests(TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"index.sqlite3"

    def make(self,rows,**kwargs):
        with patch("tools.build_opensubtitles.rows",return_value=iter(rows)):
            build([("en","fixture.zip")],self.path,**kwargs)
        c=SubtitleCorpus(self.path)
        self.addCleanup(c.close)
        return c

    def test_long_phrase_80_percent_and_short_phrase_strong_threshold(self):
        long=[row("We should leave now.","علينا المغادرة الآن.",i) for i in range(1,5)]
        long.append(row("We should leave now.","انتظر قليلا.",5))
        short=[row("Come here.","تعال هنا.",i) for i in range(1,6)]
        weak=[row("Go away.","ابتعد عني.",i) for i in range(1,5)]
        c=self.make(long+short+weak,min_films=3,min_agreement=80,expanded=True)
        self.assertEqual(c.entries,2)
        self.assertEqual(c.lookup("We should leave now.","en"),"علينا المغادرة الآن.")
        self.assertEqual(c.lookup("Come here.","en"),"تعال هنا.")
        self.assertIsNone(c.lookup("Go away.","en"))
        self.assertIsNone(c.lookup("We should leave soon.","en"))

    def test_whitespace_and_unicode_equivalence_votes_preserve_original(self):
        targets=["أريد أن أذهب.","أريد  أن أذهب.","ا\u0654ريد أن أذهب."]
        c=self.make([row("I want to go.",t,i) for i,t in enumerate(targets,1)],
                    min_films=3,min_agreement=80,expanded=True)
        self.assertIn(c.lookup("I want to go.","en"),targets)

    def test_conflicting_film_and_one_word_not_counted_as_agreement(self):
        rows=[row("We must leave.","يجب أن نغادر.",i) for i in range(1,4)]
        rows.append(row("We must leave.","ابق هنا.",1))
        rows.extend(row("Yes.","نعم.",i) for i in range(1,15))
        with self.assertRaises(ValueError):
            self.make(rows,min_films=3,min_agreement=80,expanded=True)

    def test_strong_consensus_first_under_capacity(self):
        rows=[row("We must leave.","يجب أن نغادر.",i) for i in range(1,7)]
        rows.extend(row("We can stay.","يمكننا البقاء.",i) for i in range(1,9))
        rows.extend(row("We can stay.","لنذهب الآن.",i) for i in range(9,11))
        c=self.make(rows,max_entries=1,min_films=3,min_agreement=80,expanded=True)
        self.assertEqual(c.lookup("We must leave.","en"),"يجب أن نغادر.")
        self.assertIsNone(c.lookup("We can stay.","en"))

    def test_default_manual_mode_does_not_accept_two_words(self):
        with self.assertRaises(ValueError):
            self.make([row("Come here.","تعال هنا.",i) for i in range(1,10)])
