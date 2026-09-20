"""A small bounded, thread-safe, per-process TTL cache.

Sits in front of Redis for the values read on nearly every request -- token
validations above all. A Redis hit still costs a network round trip to another
host plus a decode; a local hit costs a dict lookup.

Keep the TTLs short. Each process holds its own copy and nothing invalidates it
across processes, so the TTL *is* the propagation delay for a revoked token.
"""
import threading
import time
from collections import OrderedDict

_MISSING = object()


class LocalTTLCache:

    def __init__(self, maxsize=2048, ttl=30):
        self.maxsize = maxsize
        self.ttl = ttl
        self._data = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key, default=None):
        with self._lock:
            item = self._data.get(key, _MISSING)
            if item is _MISSING:
                return default
            value, expires_at = item
            if expires_at <= time.monotonic():
                del self._data[key]
                return default
            self._data.move_to_end(key)
            return value

    def set(self, key, value, ttl=None):
        # The instance TTL is a ceiling, not a default: a caller asking for
        # longer than this cache is meant to hold anything gets the ceiling.
        ttl = self.ttl if ttl is None else min(ttl, self.ttl)
        if ttl <= 0:
            return
        with self._lock:
            self._data[key] = (value, time.monotonic() + ttl)
            self._data.move_to_end(key)
            while len(self._data) > self.maxsize:
                self._data.popitem(last=False)

    def delete(self, key):
        with self._lock:
            self._data.pop(key, None)

    def clear(self):
        with self._lock:
            self._data.clear()
