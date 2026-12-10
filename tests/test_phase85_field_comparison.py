"""Field comparison uses measurements, not invented baseline or quality."""
from unittest import TestCase

from tools.compare_field_runs import compare


def run(elapsed, condition="cold", outcome="ok", **extra):
    return dict(condition=condition, outcome=outcome, elapsed=elapsed, **extra)


class FieldComparisonTests(TestCase):
    def test_median_range_failures_and_separate_cache_groups(self):
        result = compare({"comparable": True,
                          "baseline": [run(100),run(90),run(110),run(1,"warm"),
                                       run(3,outcome="failed")],
                          "candidate": [run(80),run(70),run(90),run(2,"warm"),
                                        run(4,outcome="partial")]})
        cold = result["conditions"]["cold"]
        self.assertEqual(cold["baseline"]["metrics"]["elapsed"],
                         {"n":3,"median":100,"min":90,"max":110})
        self.assertEqual(cold["baseline"]["failed"],1)
        self.assertEqual(cold["candidate"]["partial"],1)
        self.assertEqual(cold["median_reduction_percent"]["elapsed"],20)
        self.assertEqual(result["conditions"]["warm"]["median_reduction_percent"],{})
        self.assertFalse(result["automatic_acceptance"])

    def test_rtf_and_review_are_not_inferred_from_speed(self):
        before = [run(100, audio_seconds=120, transcribe=60)]*3
        after = [run(50, audio_seconds=120, transcribe=30,
                     review={"meaning":"fail","timing":"pass"})]*3
        result = compare({"comparable":True,"baseline":before,"candidate":after})
        cold = result["conditions"]["cold"]
        self.assertEqual(cold["median_reduction_percent"]["rtf"],50)
        self.assertEqual(cold["candidate"]["human_review"]["meaning"]["fail"],3)
        self.assertEqual(cold["candidate"]["human_review"]["coverage"]["unknown"],3)
        self.assertFalse(result["automatic_acceptance"])

    def test_missing_metrics_and_unknown_conditions_have_no_claim(self):
        rows = [run(None,"unknown",transcribe=1,audio_seconds=10)]*3
        result = compare({"comparable":True,"baseline":rows,"candidate":rows})
        unknown = result["conditions"]["unknown"]
        self.assertEqual(unknown["median_reduction_percent"],{})
        self.assertEqual(unknown["baseline"]["metrics"]["elapsed"],{"n":0})
        self.assertEqual(unknown["baseline"]["metrics"]["rtf"],{"n":0})

    def test_invalid_or_noncomparable_data_rejected(self):
        for rows in ([run(float("nan"))],[run(-1)],[run(1,url="private")],
                     [run(1,review={"meaning":"private text"})],[run(True)],
                     [run(1,bytes=1.5)],[run(1,audio_seconds=0)]):
            with self.assertRaises(ValueError):
                compare({"comparable":True,"baseline":rows,"candidate":[run(2)]})
        with self.assertRaises(ValueError):
            compare({"comparable":False,"baseline":[run(1)],"candidate":[run(2)]})
