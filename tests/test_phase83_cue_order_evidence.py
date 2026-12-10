"""Cue order evidence without broadening the existing repair policy."""
from unittest import TestCase
from unittest.mock import patch

from providers import ProviderError
from runtime_safety import RuntimeEvents
from subtitle_download import validate_srt, MAX_REPAIR_PAIRS


def stamp(ms):
    return f"00:{ms//60000:02d}:{ms//1000%60:02d},{ms%1000:03d}"


def srt(intervals):
    return ("\n\n".join(f"{i}\n{stamp(start)} --> {stamp(end)}\nPrivate cue {i}"
                        for i,(start,end) in enumerate(intervals,1))+"\n").encode()


class CueOrderEvidenceTests(TestCase):
    def setUp(self):
        self.events = RuntimeEvents()
        p = patch("subtitle_download.runtime_events", self.events)
        p.start()
        self.addCleanup(p.stop)

    def test_isolated_swap_preserves_text_and_times(self):
        original = srt([(3000,4000),(1000,2000)])
        output = validate_srt(original,"en")
        self.assertEqual(output,
                         b"1\n00:00:01,000 --> 00:00:02,000\nPrivate cue 2\n\n"
                         b"2\n00:00:03,000 --> 00:00:04,000\nPrivate cue 1\n")
        self.assertIn("cue_validation | ok | cue_order_repaired | count=1",
                      self.events.report())
        self.assertEqual(validate_srt(output,"en"),output)
        self.assertEqual(self.events.report().count("cue_order_repaired"),1)
        self.assertNotIn("Private cue",self.events.report())
        self.assertNotIn("00:00:01,000",self.events.report())

    def test_ordered_overlaps_unchanged_and_not_counted_as_repairs(self):
        original = srt([(1000,4000),(2000,3000)])
        self.assertEqual(validate_srt(original,"en"),original)
        self.assertNotIn("cue_validation",self.events.report())

    def test_rejection_categories_keep_legacy_error(self):
        cases = (
            ([(3000,5000),(2000,4000)], "cue_order_overlap"),
            ([(40000,41000),(1000,2000)], "cue_order_span"),
            ([(0,2500),(4000,5000),(2000,3000)], "cue_order_neighbor"),
            ([(1000,1000)], "cue_interval_invalid"),
        )
        for intervals, code in cases:
            with self.subTest(code=code):
                with self.assertRaisesRegex(ProviderError, "^Invalid subtitle cue order or duration$"):
                    validate_srt(srt(intervals),"en")
                self.assertIn("cue_validation | failed | "+code,self.events.report())
        self.assertNotIn("cue_order_repaired",self.events.report())
        self.assertNotIn("Private cue",self.events.report())

    def test_repair_budget_is_unchanged(self):
        intervals = []
        for i in range(MAX_REPAIR_PAIRS+1):
            start = i*4000
            intervals.extend([(start+2000,start+3000),(start,start+1000)])
        self.assertEqual(validate_srt(srt(intervals[:-2]),"en").count(b"Private cue"),
                         MAX_REPAIR_PAIRS*2)
        with self.assertRaisesRegex(ProviderError,"Invalid subtitle cue order or duration"):
            validate_srt(srt(intervals),"en")
        self.assertIn("cue_order_budget",self.events.report())
        self.assertEqual(self.events.report().count("cue_order_repaired"),1)
