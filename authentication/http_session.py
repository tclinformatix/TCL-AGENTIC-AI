"""Keep-alive HTTP sessions for calls into the Nexora mesh.

A bare ``requests.post`` opens a new TCP connection -- and for an https URL, a
new TLS handshake -- for every call. On the token-validation path that is once
per uncached request. A ``Session`` pools them instead.

Sessions are per thread: ``requests.Session`` is not documented as thread-safe,
and ASGI's thread pool would otherwise have several coroutines sharing one
connection pool unsafely.
"""
import threading

import requests
from requests.adapters import HTTPAdapter
from urllib3.exceptions import ConnectTimeoutError, MaxRetryError, NewConnectionError
from urllib3.util.retry import Retry

_local = threading.local()


class _RetryRefusedConnect(Retry):
    """Retry a connect that was refused, never one that timed out.

    A refused connect costs nothing and is what a peer mid-restart looks like;
    retrying a timed-out one would multiply the caller's timeout.
    """

    def increment(self, method=None, url=None, response=None, error=None,
                  _pool=None, _stacktrace=None):
        # NewConnectionError subclasses ConnectTimeoutError, so test it first.
        if isinstance(error, ConnectTimeoutError) and not isinstance(error, NewConnectionError):
            raise MaxRetryError(_pool, url, error) from error
        return super().increment(method, url, response, error, _pool, _stacktrace)


# Covers a peer's dev-server autoreload (~5s). The request was never sent, so
# retrying is safe for POST; read errors are re-raised untouched (read=False).
_RETRY = _RetryRefusedConnect(
    total=None, connect=4, read=False, status=0, other=0, backoff_factor=0.5,
)


def get_session():
    session = getattr(_local, 'session', None)
    if session is None:
        session = requests.Session()
        adapter = HTTPAdapter(pool_connections=4, pool_maxsize=8, max_retries=_RETRY)
        session.mount('http://', adapter)
        session.mount('https://', adapter)
        _local.session = session
    return session


def reset_session():
    """Drop this thread's session. Used by tests."""
    session = getattr(_local, 'session', None)
    if session is not None:
        session.close()
        _local.session = None
