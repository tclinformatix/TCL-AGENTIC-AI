"""The Nexora mesh request signature.

Every service-to-service call in this suite -- ERP to HRM, HRM to ERP, and now
Nexora AI to either -- proves itself the same way: three headers and an HMAC
over a string built from two of them plus the request body.

    X-Service-Name       the caller's name, e.g. "nexora_ai"
    X-Timestamp          unix time, as a string
    X-Service-Signature  hex HMAC-SHA256 of "<name>:<timestamp>:<body>"

This module is the single implementation of that scheme on this side, used by
both directions: :mod:`service_gateway.client` signs outgoing requests with
:func:`sign`, and :class:`authentication.service_auth.ServiceAuthentication`
verifies incoming ones with :func:`verify`.

Two properties are worth stating explicitly, because both are load-bearing:

* **The body is inside the signature.** A proxy that reformats JSON, or a
  client that signs a dict and then sends a differently-ordered serialisation
  of it, produces a signature that will not verify. Sign the exact bytes you
  send -- :func:`sign` takes a string for that reason.
* **The timestamp is inside the signature.** A captured request cannot be
  replayed once it falls outside the tolerance window, and the window is
  compared in both directions so a clock ahead of ours is rejected too.

The scheme is fixed by HRM and ERP, which already run it in production. Nothing
here may drift from ``authentication/utils/service_auth.py`` in HRM or
``sync_consumer/authentication.py`` in ERP -- ``tests/service_auth/`` pins that
with the sibling implementations reproduced independently.
"""
import hashlib
import hmac
import time

HEADER_SERVICE = 'X-Service-Name'
HEADER_SIGNATURE = 'X-Service-Signature'
HEADER_TIMESTAMP = 'X-Timestamp'

DEFAULT_TOLERANCE_SECONDS = 300


def build_message(service_name, timestamp, body):
    """The exact string that gets signed.

    Kept separate from :func:`sign` so tests can assert on it, and so a reader
    comparing this file with HRM's verifier has one line to compare.
    """
    return f"{service_name}:{timestamp}:{body}"


def sign(secret, service_name, timestamp, body):
    """Hex HMAC-SHA256 over ``"<service_name>:<timestamp>:<body>"``."""
    if not secret:
        raise ValueError("Cannot sign a mesh request without a secret")
    message = build_message(service_name, timestamp, body)
    return hmac.new(
        secret.encode('utf-8'),
        message.encode('utf-8'),
        hashlib.sha256,
    ).hexdigest()


def verify(secret, service_name, timestamp, body, provided_signature):
    """Whether ``provided_signature`` is the signature we would have produced.

    Compared in constant time: a byte-by-byte comparison that returns early
    leaks, through its timing, how much of a guessed signature was correct.
    """
    if not provided_signature:
        return False
    try:
        expected = sign(secret, service_name, timestamp, body)
    except ValueError:
        return False
    return hmac.compare_digest(provided_signature, expected)


def timestamp_now():
    """The timestamp to send. A string, because that is what gets signed."""
    return str(int(time.time()))


def timestamp_is_fresh(timestamp, tolerance=DEFAULT_TOLERANCE_SECONDS, now=None):
    """Whether a request's timestamp is within ``tolerance`` seconds of ours.

    Absolute difference, not elapsed time: a caller whose clock runs ahead is
    as suspect as a request replayed from an hour ago, and accepting the former
    would hand an attacker a signature valid arbitrarily far into the future.
    """
    try:
        request_time = float(timestamp)
    except (TypeError, ValueError):
        return False
    return abs((time.time() if now is None else now) - request_time) <= tolerance


def signed_headers(secret, service_name, body, extra=None, user_token=None):
    """The complete header set for an outgoing mesh request.

    ``user_token`` is the calling *person's* HRM JWT, forwarded untouched. That
    forwarding is what keeps this service from being a privilege escalation: an
    agent acting for someone reaches HRM and ERP as that someone, and is
    refused exactly the things they would be refused.
    """
    timestamp = timestamp_now()
    headers = {
        'Content-Type': 'application/json',
        HEADER_SERVICE: service_name,
        HEADER_TIMESTAMP: timestamp,
        HEADER_SIGNATURE: sign(secret, service_name, timestamp, body),
        'User-Agent': f'{service_name}-ServiceClient/1.0',
    }
    if user_token:
        headers['Authorization'] = f'Bearer {user_token}'
    if extra:
        headers.update(extra)
    return headers


def read_header(request, header_name):
    """Read a header from either a DRF request or a plain Django one."""
    headers = getattr(request, 'headers', None)
    if headers is not None:
        value = headers.get(header_name)
        if value:
            return value
    meta_key = 'HTTP_' + header_name.upper().replace('-', '_')
    return request.META.get(meta_key)
