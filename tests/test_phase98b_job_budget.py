"""Offline cumulative job budget contracts; no network or model work."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError
import unittest
from unittest.mock import patch

from media_budget import BudgetFailure, BudgetLimits, BudgetReason, JobBudget, Resource


def limits(**changes):
    values = dict(requests=3, input_bytes=10, decoded_bytes=20,
                  parser_units=4, attempts=2, temp_bytes=12,
                  concurrency=1, seconds=10)
    values.update(changes)
    return BudgetLimits(**values)


class JobBudgetTests(unittest.TestCase):
    def assert_reason(self, reason, call, *args):
        with self.assertRaises(BudgetFailure) as error:
            call(*args)
        self.assertIs(error.exception.reason, reason)
        return error.exception

    def test_limits_are_explicit_and_immutable(self):
        self.assert_reason(BudgetReason.INVALID, JobBudget, None)
        with self.assertRaises(FrozenInstanceError):
            limits().requests = 100

    def test_invalid_limits(self):
        for changes in (dict(requests=True), dict(input_bytes=-1),
                        dict(decoded_bytes=1.5), dict(parser_units=2**63),
                        dict(concurrency=0), dict(seconds=float("nan")),
                        dict(seconds=float("inf")), dict(seconds=0),
                        dict(seconds=True), dict(seconds=86401)):
            with self.subTest(changes=changes):
                self.assert_reason(BudgetReason.INVALID, lambda: limits(**changes))

    def test_every_cumulative_limit(self):
        policy = limits()
        for resource in Resource:
            with self.subTest(resource=resource):
                job = JobBudget(policy)
                cap = getattr(policy, resource.value)
                job.charge({resource: cap})
                error = self.assert_reason(BudgetReason.LIMIT, job.charge, {resource: 1})
                self.assertIs(error.resource, resource)
                self.assertEqual(job.snapshot()["used"][resource.value], cap)

    def test_zero_limit_rejects_work(self):
        job = JobBudget(limits(requests=0))
        self.assert_reason(BudgetReason.LIMIT, job.charge, {Resource.REQUESTS: 1})

    def test_atomic_multi_resource_reservation(self):
        job = JobBudget(limits())
        before = job.snapshot()
        self.assert_reason(BudgetReason.LIMIT, job.charge,
                           {Resource.REQUESTS: 1, Resource.INPUT_BYTES: 11})
        self.assertEqual(job.snapshot(), before)
        job.charge({Resource.REQUESTS: 1, Resource.INPUT_BYTES: 10})
        self.assertEqual(job.snapshot()["used"]["requests"], 1)
        self.assertEqual(job.snapshot()["used"]["input_bytes"], 10)

    def test_invalid_charges_do_not_mutate(self):
        job = JobBudget(limits())
        before = job.snapshot()
        for amounts in ({}, {"requests": 1}, {Resource.REQUESTS: True},
                        {Resource.REQUESTS: 0}, {Resource.REQUESTS: -1},
                        {Resource.REQUESTS: 1.5}, {Resource.REQUESTS: 2**63},
                        [(Resource.REQUESTS, 1)]):
            self.assert_reason(BudgetReason.INVALID, job.charge, amounts)
        self.assertEqual(job.snapshot(), before)

    def test_failed_work_keeps_charges_and_releases_slot(self):
        job = JobBudget(limits())
        with self.assertRaisesRegex(RuntimeError, "fixture"):
            with job.slot():
                job.charge({Resource.ATTEMPTS: 1, Resource.TEMP_BYTES: 5})
                raise RuntimeError("fixture")
        self.assertEqual(job.snapshot()["active"], 0)
        self.assertEqual(job.snapshot()["used"]["attempts"], 1)
        self.assertEqual(job.snapshot()["used"]["temp_bytes"], 5)
        with job.slot():
            job.charge({Resource.ATTEMPTS: 1})
        self.assert_reason(BudgetReason.LIMIT, job.charge, {Resource.ATTEMPTS: 1})

    def test_concurrency_rejection_and_release(self):
        job = JobBudget(limits())
        with job.slot():
            self.assertEqual(job.snapshot()["active"], 1)
            self.assert_reason(BudgetReason.CONCURRENCY, lambda: job.slot().__enter__())
        with job.slot():
            self.assertEqual(job.snapshot()["active"], 1)
        self.assertEqual(job.snapshot()["active"], 0)

    def test_threaded_reservations_never_oversubscribe(self):
        job = JobBudget(limits(requests=5, input_bytes=10))
        def reserve(_):
            try:
                job.charge({Resource.REQUESTS: 1, Resource.INPUT_BYTES: 2})
                return True
            except BudgetFailure as error:
                if error.reason is not BudgetReason.LIMIT:
                    raise
                return False
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(reserve, range(40)))
        self.assertEqual(sum(results), 5)
        self.assertEqual(job.snapshot()["used"]["requests"], 5)
        self.assertEqual(job.snapshot()["used"]["input_bytes"], 10)

    def test_deadline_is_whole_job_and_not_reset_by_attempt(self):
        with patch("media_budget.monotonic", return_value=100) as clock:
            job = JobBudget(limits(seconds=5))
            clock.return_value = 104
            with job.slot():
                job.charge({Resource.ATTEMPTS: 1})
                self.assertEqual(job.remaining_seconds(), 1)
                clock.return_value = 105
                self.assert_reason(BudgetReason.DEADLINE, job.remaining_seconds)
                self.assert_reason(BudgetReason.DEADLINE, job.charge,
                                   {Resource.REQUESTS: 1})
            self.assertTrue(job.snapshot()["expired"])
            self.assertEqual(job.snapshot()["active"], 0)
            self.assert_reason(BudgetReason.DEADLINE, lambda: job.slot().__enter__())

    def test_cancel_is_terminal_and_cleanup_still_releases(self):
        job = JobBudget(limits())
        with job.slot():
            job.cancel()
            job.cancel()
            self.assert_reason(BudgetReason.CANCELLED, job.remaining_seconds)
            self.assert_reason(BudgetReason.CANCELLED, job.charge, {Resource.REQUESTS: 1})
        self.assertTrue(job.snapshot()["cancelled"])
        self.assertEqual(job.snapshot()["active"], 0)
        self.assert_reason(BudgetReason.CANCELLED, lambda: job.slot().__enter__())

    def test_job_isolation_and_detached_snapshot(self):
        first, second = JobBudget(limits()), JobBudget(limits())
        first.charge({Resource.REQUESTS: 1})
        state = first.snapshot()
        state["used"]["requests"] = 99
        first.cancel()
        self.assertEqual(first.snapshot()["used"]["requests"], 1)
        self.assertEqual(second.snapshot()["used"]["requests"], 0)
        self.assertFalse(second.snapshot()["cancelled"])
        second.charge({Resource.REQUESTS: 1})

    def test_reserve_up_to_limits_and_no_refund(self):
        job = JobBudget(limits(input_bytes=10))
        self.assertEqual(job.reserve_up_to(Resource.INPUT_BYTES, 7), 7)
        self.assertEqual(job.reserve_up_to(Resource.INPUT_BYTES, 7), 3)
        self.assert_reason(BudgetReason.LIMIT, job.reserve_up_to, Resource.INPUT_BYTES, 1)
        self.assertEqual(job.snapshot()["used"]["input_bytes"], 10)

    def test_reserve_up_to_invalid_and_cancelled(self):
        job = JobBudget(limits())
        for resource, amount in (("input_bytes", 1), (Resource.INPUT_BYTES, 0),
                                 (Resource.INPUT_BYTES, True)):
            self.assert_reason(BudgetReason.INVALID, job.reserve_up_to, resource, amount)
        self.assertEqual(job.snapshot()["used"]["input_bytes"], 0)
        job.cancel()
        self.assert_reason(BudgetReason.CANCELLED, job.reserve_up_to, Resource.INPUT_BYTES, 1)

    def test_fixed_diagnostics(self):
        job = JobBudget(limits(requests=0))
        error = self.assert_reason(BudgetReason.LIMIT, job.charge, {Resource.REQUESTS: 1})
        self.assertEqual(str(error), "budget_limit:requests")
        self.assertEqual(set(job.snapshot()), {"used", "active", "cancelled", "expired"})
        self.assertEqual(set(job.snapshot()["used"]), {r.value for r in Resource})
