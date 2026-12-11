"""Queue timing and owner isolation regressions."""
from unittest import TestCase
from unittest.mock import patch

from job_status import JobRegistry, JobStatus


class QueueStatusTests(TestCase):
    def setUp(self):
        self.now = 100.0
        events = patch("job_status.runtime_events")
        events.start()
        self.addCleanup(events.stop)

    def job(self, owner="owner"):
        return JobStatus(owner, clock=lambda: self.now)

    def test_wait_is_retained_after_activation(self):
        job = self.job()
        self.now += 45
        job.activate()
        self.now += 15
        self.assertEqual(job.queued_elapsed(), 45)
        self.assertEqual(job.elapsed(), 15)
        self.assertIn("وقت الانتظار قبل المعالجة: 0:00:45", job.render())
        self.assertIn("وقت المعالجة المنقضي: 0:00:15", job.render())

    def test_repeated_activation_does_not_reset_timing_or_stage(self):
        job = self.job()
        self.now += 10
        job.activate()
        job.note("download")
        self.now += 20
        job.activate()
        self.assertEqual(job.queued_elapsed(), 10)
        self.assertEqual(job.elapsed(), 20)
        self.assertEqual(job.stage, "download")
        closed = self.job()
        closed.finish()
        closed.activate()
        self.assertIsNone(closed.started)

    def test_oldest_wait_is_visible_even_with_active_job(self):
        registry = JobRegistry()
        active = self.job()
        active.activate()
        self.now += 5
        oldest = self.job()
        self.now += 10
        newest = self.job()
        self.now += 20
        registry.jobs = [active, newest, oldest]
        rendered = registry.render("owner")
        self.assertIn("طلباتك المنتظرة: 2", rendered)
        self.assertIn("أقدم طلب: 0:00:30 في الانتظار", rendered)

    def test_queue_summary_is_owner_scoped(self):
        registry = JobRegistry()
        other = self.job("other")
        self.now += 60
        own = self.job("owner")
        self.now += 3
        registry.jobs = [other, own]
        self.assertIn("طلباتك المنتظرة: 1", registry.render("owner"))
        self.assertIn("أقدم طلب: 0:00:03 في الانتظار", registry.render("owner"))
        self.assertNotIn("0:01:03", registry.render("owner"))
        self.assertIn("طلباتك المنتظرة: 0", registry.render(None))
