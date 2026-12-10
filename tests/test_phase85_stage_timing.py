"""Offline qualification of per-job stage timing using a deterministic clock."""
from unittest import TestCase
from unittest.mock import patch

from job_status import JobStatus
from runtime_safety import RuntimeEvents


class StageTimingTests(TestCase):
    def setUp(self):
        self.now = 0.0
        self.events = RuntimeEvents()
        p = patch("job_status.runtime_events", self.events)
        p.start()
        self.addCleanup(p.stop)
        self.job = JobStatus("private-owner", clock=lambda: self.now)

    def at(self, seconds, stage, progress=None):
        self.now = seconds
        self.job.note(stage, progress)

    def test_repeated_stages_and_queue_are_separate(self):
        self.now = 2
        self.job.activate()
        self.at(3, "download")
        self.at(4, "download", 10)
        self.at(8, "transcribe")
        self.at(12, "download")
        self.at(15, "translate")
        self.at(20, "send")
        self.at(22, "done")
        self.now = 30
        self.job.finish()
        report = self.events.report()
        for stage, elapsed in (("queued",2),("validate",1),("download",8),
                               ("transcribe",4),("translate",5),("send",2)):
            self.assertIn(f"job_stage_timing | ok | job_stage_{stage} | elapsed={elapsed:.2f}s",
                          report)
        self.assertEqual(report.count("job_stage_download"),1)
        self.assertNotIn("job_stage_done",report)
        self.assertNotIn("private-owner",report)
        self.assertNotIn(self.job.trace,report)

    def test_failure_closes_last_processing_stage(self):
        self.job.activate()
        self.at(1,"metadata")
        self.at(6,"failed")
        self.now = 9
        self.job.finish()
        self.assertIn("job_stage_timing | failed | job_stage_metadata | elapsed=5.00s",
                      self.events.report())
        self.assertNotIn("job_stage_failed",self.events.report())

    def test_early_close_records_partial_once(self):
        self.job.activate()
        self.at(1,"download")
        self.now = 3
        self.job.finish()
        first = self.events.report()
        self.assertIn("job_stage_timing | partial | job_stage_download | elapsed=2.00s",first)
        self.now = 10
        self.job.finish()
        self.job.note("done")
        self.assertEqual(first,self.events.report())

    def test_no_events_during_active_progress_and_queue_only_partial(self):
        self.now = 2
        self.assertNotIn("job_stage_timing |",self.events.report())
        self.job.finish()
        self.assertIn("job_stage_timing | partial | job_stage_queued | elapsed=2.00s",
                      self.events.report())
