"""A circuit breaker per downstream service.

When HRM is struggling, the worst thing this service can do is keep calling it.
Every retry is load HRM has to shed, and every call that will fail anyway is a
request of ours held open waiting for it -- so one slow dependency becomes two
slow services and then a queue of stuck workers.

After ``SERVICE_BREAKER_THRESHOLD`` consecutive failures the breaker opens and
calls fail immediately for ``SERVICE_BREAKER_RESET_SECONDS``. Then one call is
let through: if it succeeds the breaker closes, if it fails the wait starts
again. The failing service gets room to recover instead of a stampede the
moment it comes back.

State is per process, not shared through Redis. That is a deliberate trade:
sharing it would mean a Redis write on every single call to record a success,
which is exactly the kind of constant background cost this service is supposed
to avoid. The cost of not sharing is that each worker process discovers an
outage for itself -- a handful of extra failed calls, once, per process.
"""
import threading
import time

from django.conf import settings


class CircuitOpen(Exception):
    """Raised instead of making a call the breaker has decided will fail."""

    def __init__(self, service, retry_after):
        self.service = service
        self.retry_after = retry_after
        super().__init__(
            f"{service} is not answering; not retrying for another "
            f"{int(retry_after)}s"
        )


class CircuitBreaker:

    _instances = {}
    _registry_lock = threading.Lock()

    def __init__(self, name, threshold=None, reset_seconds=None):
        self.name = name
        self._threshold = threshold
        self._reset_seconds = reset_seconds
        self._lock = threading.Lock()
        self._failures = 0
        self._opened_at = None
        # Set while the one trial call after a cooldown is in flight, so the
        # other threads keep failing fast instead of all probing at once.
        self._probing = False

    @classmethod
    def for_service(cls, name):
        with cls._registry_lock:
            breaker = cls._instances.get(name)
            if breaker is None:
                breaker = cls(name)
                cls._instances[name] = breaker
            return breaker

    @classmethod
    def reset_all(cls):
        """Clear every breaker. Used by the test runner between suites."""
        with cls._registry_lock:
            for breaker in cls._instances.values():
                breaker.reset()

    @property
    def threshold(self):
        if self._threshold is not None:
            return self._threshold
        return getattr(settings, 'SERVICE_BREAKER_THRESHOLD', 5)

    @property
    def reset_seconds(self):
        if self._reset_seconds is not None:
            return self._reset_seconds
        return getattr(settings, 'SERVICE_BREAKER_RESET_SECONDS', 60)

    @property
    def is_open(self):
        with self._lock:
            return self._opened_at is not None

    def before_call(self):
        """Raise :class:`CircuitOpen` if this call should not be attempted."""
        with self._lock:
            if self._opened_at is None:
                return
            elapsed = time.monotonic() - self._opened_at
            if elapsed < self.reset_seconds:
                raise CircuitOpen(self.name, self.reset_seconds - elapsed)
            if self._probing:
                # Someone else is already finding out. Do not pile on.
                raise CircuitOpen(self.name, self.reset_seconds)
            self._probing = True

    def record_success(self):
        with self._lock:
            self._failures = 0
            self._opened_at = None
            self._probing = False

    def record_failure(self):
        with self._lock:
            self._probing = False
            self._failures += 1
            if self._failures >= self.threshold:
                # Restart the cooldown from now, so a failed probe buys another
                # full window rather than reopening a circuit that is already
                # past its reset time.
                self._opened_at = time.monotonic()

    def reset(self):
        with self._lock:
            self._failures = 0
            self._opened_at = None
            self._probing = False

    def snapshot(self):
        """State for the health endpoint."""
        with self._lock:
            return {
                'service': self.name,
                'open': self._opened_at is not None,
                'consecutive_failures': self._failures,
            }
