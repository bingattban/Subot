"""Safe stage timing and bounded progress telemetry."""
from unittest import TestCase
from job_status import JobStatus, JobRegistry

class JobTraceTests(TestCase):
    def test_stage_time_progress_and_final_state(self):
        now=[0.]
        with self.assertLogs("job_status",level="INFO") as logs:
            job=JobStatus("private-owner",clock=lambda:now[0])
            now[0]=4
            job.activate()
            now[0]=6
            job.note("transcribe",0)
            for percent in range(1,101):
                job.note("transcribe",percent)
            now[0]=20
            job.note("send")
            now[0]=23
            job.note("done")
            job.finish()
            job.finish()
        text="\n".join(logs.output)
        self.assertIn("stage=queued ended elapsed=4.00s next=validate",text)
        self.assertIn("stage=transcribe ended elapsed=14.00s next=send",text)
        self.assertEqual(text.count("stage=transcribe progress="),11)
        self.assertEqual(text.count("outcome=done"),1)
        self.assertNotIn("private-owner",text)

    def test_unknown_stage_and_early_exit_are_safe(self):
        registry=JobRegistry()
        with self.assertLogs("job_status",level="INFO") as logs:
            job=registry.add("private-owner")
            job.activate()
            job.event({"stage":"private-title","percent":float("nan"),"message":"private-url"})
            registry.remove(job)
        text="\n".join(logs.output)
        self.assertIn("outcome=ended_without_completion",text)
        for secret in ("private-owner","private-title","private-url"):
            self.assertNotIn(secret,text)
        self.assertEqual(registry.jobs,[])

    def test_failed_job_has_explicit_final_status(self):
        with self.assertLogs("job_status",level="INFO") as logs:
            job=JobStatus("owner")
            job.activate()
            job.note("failed")
            job.finish()
        self.assertIn("outcome=failed","\n".join(logs.output))
