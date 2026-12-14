"""Inactive job-local cumulative resource accounting for qualified adapters.

Explicit caller-supplied limits only; no production defaults or activation.
Callers must reserve before work and enforce I/O and subprocess bounds.
This ledger does not interrupt I/O, inspect files, or impose OS resource limits.
"""
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from math import isfinite
from threading import Lock
from time import monotonic

_MAX_COUNT = (1 << 63) - 1
MAX_JOB_WORKSPACE_CREATIONS = 16  # Qualification-only cumulative ceiling.


class Resource(str, Enum):
    REQUESTS = "requests"
    INPUT_BYTES = "input_bytes"
    DECODED_BYTES = "decoded_bytes"
    PARSER_UNITS = "parser_units"
    ATTEMPTS = "attempts"
    TEMP_BYTES = "temp_bytes"


class BudgetReason(str, Enum):
    INVALID = "invalid_budget"
    LIMIT = "budget_limit"
    CONCURRENCY = "concurrency_limit"
    DEADLINE = "deadline"
    CANCELLED = "cancelled"
    WORKSPACE_LIMIT = "workspace_creation_limit"


class BudgetFailure(RuntimeError):
    def __init__(self, reason, resource=None):
        self.reason = reason
        self.resource = resource
        # Fixed diagnostic tokens only; no job identity, path or raw inputs.
        super().__init__(reason.value if resource is None
                         else reason.value + ":" + resource.value)


def _count(value, *, allow_zero=False):
    if (type(value) is not int or not (0 if allow_zero else 1) <= value <= _MAX_COUNT):
        raise BudgetFailure(BudgetReason.INVALID)
    return value


@dataclass(frozen=True)
class BudgetLimits:
    requests: int
    input_bytes: int
    decoded_bytes: int
    parser_units: int
    attempts: int
    temp_bytes: int
    concurrency: int
    seconds: float

    def __post_init__(self):
        for resource in Resource:
            _count(getattr(self, resource.value), allow_zero=True)
        _count(self.concurrency)
        # A bounded numeric contract, not an approved runtime time allowance.
        if (type(self.seconds) not in (int, float)
                or not 0 < self.seconds <= 86400
                or not isfinite(self.seconds)):
            raise BudgetFailure(BudgetReason.INVALID)


class JobBudget:
    """Thread-safe ledger. No resets or cumulative refunds; create per job.

    Charge only known integer upper bounds BEFORE performing work. Reserve
    each fetch/redirect/attempt, and each bounded chunk before accepting
    decoded output or writing it. Caller must account for all nested work
    with this same object, including failed operations. TEMP_BYTES counts
    cumulative permitted writes, not actual disk usage or current occupancy.
    A failed reservation leaves every counter unchanged.
    """

    def __init__(self, limits):
        if type(limits) is not BudgetLimits:
            raise BudgetFailure(BudgetReason.INVALID)
        self._limits = limits
        self._used = {resource: 0 for resource in Resource}
        self._end = monotonic() + limits.seconds
        self._active = 0
        self._workspace_creations = 0
        self._cancelled = False
        self._lock = Lock()

    def _check_locked(self):
        if self._cancelled:
            raise BudgetFailure(BudgetReason.CANCELLED)
        remaining = self._end - monotonic()
        if remaining <= 0:
            raise BudgetFailure(BudgetReason.DEADLINE)
        return remaining

    def remaining_seconds(self):
        """Return remaining whole-job time for the next bounded operation."""
        with self._lock:
            return self._check_locked()

    def cancel(self):
        """Terminal cooperative cancellation; existing leases still release."""
        with self._lock:
            self._cancelled = True

    def charge(self, amounts):
        """Atomically reserve one or more cumulative resource amounts.

        Require a plain dict keyed by Resource, not untrusted text keys.
        No credits for failure or retry. No reservation is a success result.
        """
        if type(amounts) is not dict or not amounts:
            raise BudgetFailure(BudgetReason.INVALID)
        entries = tuple(amounts.items())
        for resource, value in entries:
            if type(resource) is not Resource:
                raise BudgetFailure(BudgetReason.INVALID)
            _count(value)
        with self._lock:
            self._check_locked()
            for resource, value in entries:
                if value > getattr(self._limits, resource.value) - self._used[resource]:
                    raise BudgetFailure(BudgetReason.LIMIT, resource)
            for resource, value in entries:
                self._used[resource] += value

    def reserve_workspace_creation(self):
        """Reserve one directory creation attempt before filesystem work.

        Qualification-only hard ceiling; failed attempts and removed
        directories do not replenish it. Shared across all workspaces
        using this job. Not an operating-system directory or inode quota.
        """
        with self._lock:
            self._check_locked()
            if self._workspace_creations >= MAX_JOB_WORKSPACE_CREATIONS:
                raise BudgetFailure(BudgetReason.WORKSPACE_LIMIT)
            self._workspace_creations += 1

    def reserve_up_to(self, resource, maximum):
        """Atomically charge a positive bounded allowance before a read.

        No refund for short reads, EOF or failed I/O. The returned allowance
        is the maximum the caller may request from the bounded operation.
        """
        if type(resource) is not Resource:
            raise BudgetFailure(BudgetReason.INVALID)
        _count(maximum)
        with self._lock:
            self._check_locked()
            available = getattr(self._limits, resource.value) - self._used[resource]
            if available == 0:
                raise BudgetFailure(BudgetReason.LIMIT, resource)
            amount = min(maximum, available)
            self._used[resource] += amount
            return amount

    @contextmanager
    def slot(self):
        """Acquire one concurrent work slot or reject; no unbounded queue."""
        with self._lock:
            self._check_locked()
            if self._active >= self._limits.concurrency:
                raise BudgetFailure(BudgetReason.CONCURRENCY)
            self._active += 1
        try:
            yield self
        finally:
            with self._lock:
                self._active -= 1

    def snapshot(self):
        """Return detached, fixed-field counters for local diagnostic use."""
        with self._lock:
            return {"used": {r.value: self._used[r] for r in Resource},
                    "active": self._active, "cancelled": self._cancelled,
                    "expired": monotonic() >= self._end}
