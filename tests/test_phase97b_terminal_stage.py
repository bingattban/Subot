"""Offline evidence of the last observed job stage and candidate attempt limits."""
from unittest import TestCase
from unittest.mock import Mock, patch
from job_status import JobStatus
from providers import (MovieIdentity, ProviderError, ProviderAuthError,
                       SubtitleCandidate, RankedCandidate, SearchOutcome,
                       normalize_language)
from runtime_safety import RuntimeEvents
from subtitle_download import download_best

MOVIE = MovieIdentity("Private fixture title", 2010, 42, "tt1234567")


class TerminalStageTests(TestCase):
    def setUp(self):
        self.events = RuntimeEvents()
        p = patch("job_status.runtime_events", self.events)
        p.start()
        self.addCleanup(p.stop)

    def test_last_observed_stage_not_all_prior_stages(self):
        job = JobStatus("private-owner", clock=lambda: 5)
        job.activate()
        job.note("metadata")
        job.note("translate")
        job.note("send")
        job.note("failed")
        job.note("failed")
        job.finish()
        job.finish()
        report = self.events.report()
        self.assertEqual(report.count("| video | job_failure_stage | failed | job_stage_send"), 1)
        self.assertEqual(report.count("| video | job_failure_stage |"), 1)
        self.assertNotIn("private-owner", report)
        self.assertNotIn(job.trace, report)

    def test_success_and_early_close_do_not_claim_failure_stage(self):
        for final in ("done", "translate"):
            job = JobStatus("private-owner", clock=lambda: 5)
            job.activate()
            job.note(final)
            job.finish()
        self.assertNotIn("| video | job_failure_stage |", self.events.report())

    def test_separate_jobs_do_not_share_last_stage(self):
        a = JobStatus("private-a", clock=lambda: 5)
        b = JobStatus("private-b", clock=lambda: 5)
        for job, stage in ((a, "metadata"), (b, "output")):
            job.activate()
            job.note(stage)
            job.note("failed")
        b.finish()
        a.finish()
        report = self.events.report()
        self.assertIn("| video | job_failure_stage | failed | job_stage_metadata", report)
        self.assertIn("| video | job_failure_stage | failed | job_stage_output", report)
        self.assertEqual(report.count("| video | job_failure_stage |"), 2)


class CandidateLimitTests(TestCase):
    def setUp(self):
        self.events = RuntimeEvents()
        p = patch("subtitle_download.runtime_events", self.events)
        p.start()
        self.addCleanup(p.stop)

    def outcome(self, n, error):
        provider = Mock()
        provider.key = "subdl"
        provider.download.side_effect = error
        items = tuple(RankedCandidate(provider, SubtitleCandidate(MOVIE, "en", str(i+1)),
                                      normalize_language("en")) for i in range(n))
        return provider, SearchOutcome(items, (), False)

    def test_attempt_cap_does_not_increase_download_calls(self):
        provider, result = self.outcome(3, ProviderError("private error"))
        with self.assertRaises(ProviderError):
            download_best(result, max_attempts=2)
        self.assertEqual(provider.download.call_count, 2)
        self.assertIn("| subtitle | download | failed | attempt_limit_reached | count=2", self.events.report())
        self.assertNotIn("private error", self.events.report())

    def test_all_attempts_failed_below_cap(self):
        provider, result = self.outcome(1, ProviderError("private error"))
        with self.assertRaises(ProviderError):
            download_best(result, max_attempts=3)
        self.assertEqual(provider.download.call_count, 1)
        self.assertIn("| subtitle | download | failed | candidate_attempts_exhausted | count=1", self.events.report())

    def test_auth_quarantine_skips_remaining_candidates(self):
        provider, result = self.outcome(3, ProviderAuthError("private error"))
        with self.assertRaises(ProviderError):
            download_best(result, max_attempts=5)
        self.assertEqual(provider.download.call_count, 1)
        report = self.events.report()
        self.assertIn("| subtitle | download | failed | candidate_attempts_skipped | count=1", report)
        self.assertIn("| subdl | download | auth_error", report)
        self.assertNotIn("private error", report)
