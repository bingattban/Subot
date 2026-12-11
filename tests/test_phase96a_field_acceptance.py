"""Offline acceptance evidence: paired timing and complete reviews."""
import unittest

from tools.compare_field_runs import compare


class FieldAcceptanceTests(unittest.TestCase):
    def compare_rows(self, baseline, candidate=None):
        return compare({"comparable": True, "baseline": baseline,
                        "candidate": baseline if candidate is None else candidate})

    def row(self, **fields):
        return {"condition": "cold", "outcome": "ok", **fields}

    def test_total_requires_both_durations_in_same_successful_attempt(self):
        rows = [self.row(queued=4, elapsed=6), self.row(queued=12),
                self.row(elapsed=20), self.row(queued=2, elapsed=4, outcome="failed"),
                self.row(queued=0, elapsed=0)]
        result = self.compare_rows(rows)
        stats = result["conditions"]["cold"]["baseline"]["metrics"]["total_job_seconds"]
        self.assertEqual(stats, {"n": 2, "median": 5.0, "min": 0, "max": 10})
        self.assertFalse(result["automatic_acceptance"])

    def test_total_reduction_needs_three_paired_measurements_per_side(self):
        baseline = [self.row(queued=10, elapsed=20) for _ in range(3)]
        candidate = [self.row(queued=5, elapsed=10) for _ in range(3)]
        result = self.compare_rows(baseline, candidate)
        changes = result["conditions"]["cold"]["median_reduction_percent"]
        self.assertEqual(changes["total_job_seconds"], 50.0)
        result = self.compare_rows(baseline, candidate[:2])
        self.assertNotIn("total_job_seconds",
                         result["conditions"]["cold"]["median_reduction_percent"])

    def test_combined_review_requires_all_criteria_in_same_attempt(self):
        rows = [self.row(review={"meaning": "pass", "timing": "pass", "coverage": "pass"}),
                self.row(review={"meaning": "pass", "timing": "pass"}),
                self.row(review={"coverage": "fail"}),
                self.row(),
                self.row(outcome="partial", review={"meaning": "pass",
                         "timing": "pass", "coverage": "pass"})]
        result = self.compare_rows(rows)
        review = result["conditions"]["cold"]["candidate"]["combined_human_review"]
        self.assertEqual(review, {"all_pass": 1, "any_fail": 1, "incomplete": 2})
        self.assertFalse(result["automatic_acceptance"])

    def test_unknown_conditions_are_not_comparative_evidence(self):
        rows = [self.row(condition="unknown", queued=5, elapsed=10,
                         review={"meaning": "pass", "timing": "pass", "coverage": "pass"})
                for _ in range(3)]
        result = self.compare_rows(rows)
        self.assertEqual(result["conditions"]["unknown"]["median_reduction_percent"], {})
        self.assertEqual(result["conditions"]["unknown"]["candidate"]["combined_human_review"]["all_pass"], 3)
        self.assertFalse(result["automatic_acceptance"])


if __name__ == "__main__":
    unittest.main()
