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

_local = threading.local()


def get_session():
    session = getattr(_local, 'session', None)
    if session is None:
        session = requests.Session()
        adapter = HTTPAdapter(pool_connections=4, pool_maxsize=8)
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
