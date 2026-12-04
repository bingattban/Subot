"""Bounded in-memory caching and request coalescing for movie search only."""
from collections import OrderedDict
from concurrent.futures import Future
from threading import RLock
from time import monotonic

from providers import ProviderError


class SearchBusy(ProviderError):
    reason = "busy"


class BoundedCache:
    """LRU + TTL + byte budget; concurrent identical requests share one result.

    A loader runs outside the lock. Errors and incomplete results are not cached.
    Scope each instance to one service/configuration; never persist credentials.
    """
    def __init__(self, max_entries=128, max_bytes=16*1024*1024,
                 max_inflight=4, clock=monotonic):
        if any(type(n) is not int or n <= 0 for n in
               (max_entries, max_bytes, max_inflight)):
            raise ValueError("Invalid cache limits")
        self.max_entries = max_entries
        self.max_bytes = max_bytes
        self.max_inflight = max_inflight
        self._clock = clock
        self._lock = RLock()
        self._items = OrderedDict()
        self._pending = {}
        self._bytes = 0

    def _remove(self, key):
        _, _, size = self._items.pop(key)
        self._bytes -= size

    def _expire(self):
        now = self._clock()
        for key, (expires, _, _) in list(self._items.items()):
            if expires <= now:
                self._remove(key)

    @property
    def usage(self):
        with self._lock:
            self._expire()
            return len(self._items), self._bytes

    def get_or_load(self, key, loader, policy):
        """policy(value) returns (ttl_seconds, estimated_bytes); zero TTL skips."""
        with self._lock:
            self._expire()
            if key in self._items:
                self._items.move_to_end(key)
                return self._items[key][1]
            future = self._pending.get(key)
            owner = future is None
            if owner:
                if len(self._pending) >= self.max_inflight:
                    raise SearchBusy("Movie search busy")
                future = Future()
                self._pending[key] = future
        if not owner:
            return future.result()
        try:
            value = loader()
            ttl, size = policy(value)
            with self._lock:
                self._expire()
                if ttl > 0 and type(size) is int and 0 < size <= self.max_bytes:
                    while self._items and (len(self._items) >= self.max_entries
                                           or self._bytes + size > self.max_bytes):
                        self._remove(next(iter(self._items)))
                    self._items[key] = (self._clock()+ttl, value, size)
                    self._bytes += size
                future.set_result(value)
                self._pending.pop(key, None)
            return value
        except BaseException as exc:
            with self._lock:
                future.set_exception(exc)
                self._pending.pop(key, None)
            raise
