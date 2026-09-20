"""Validating a person's HRM token.

Nexora AI cannot check a JWT itself -- it does not hold HRM's signing key and
should not. It asks HRM, over a mesh-signed request, and HRM answers with who
the token belongs to and what they may do.

That question is asked on the authenticated path of every single request, so
almost all of this file is about not asking it more often than necessary:

    per-process LocalTTLCache   ~30s   a dict lookup
        |  miss
    Redis                       ~5min  one round trip, shared by all processes
        |  miss
    HRM                                one signed HTTP call

and no layer is ever allowed to hold a validation past the token's own expiry,
so a cache can extend a session's latency budget but never its lifetime.
"""
import base64
import json
import logging
import time

import requests
from django.conf import settings
from django.core.cache import cache

from .http_session import get_session
from .local_cache import LocalTTLCache
from .signing import signed_headers

logger = logging.getLogger('nexora_ai.auth')

# Short on purpose: this is the window in which a token revoked in HRM is still
# accepted by an already-warm process.
LOCAL_AUTH_CACHE_TTL = 30
_local_auth_cache = LocalTTLCache(maxsize=4096, ttl=LOCAL_AUTH_CACHE_TTL)

CACHE_PREFIX = 'nexora_ai_auth:'


class AuthenticationError(Exception):
    """A request could not be attributed to a person.

    ``status_code`` separates "this token is no good" (401) from "we could not
    find out" (503). The distinction reaches the browser: the first should send
    someone to log in again, the second should not.
    """

    def __init__(self, message, status_code=401):
        self.message = message
        self.status_code = status_code
        super().__init__(message)

    def __str__(self):
        return f"AuthenticationError({self.status_code}): {self.message}"


def _seconds_until_expiry(token):
    """Seconds left before the JWT's ``exp``, or ``None`` if unreadable.

    Decoded without verifying the signature, which is safe only because of what
    it is used for: HRM has already verified the token, and this number is used
    exclusively to *shorten* a cache TTL. A forged ``exp`` can make us cache
    less, never longer.
    """
    try:
        payload_segment = token.split('.')[1]
        padded = payload_segment + '=' * (-len(payload_segment) % 4)
        exp = json.loads(base64.urlsafe_b64decode(padded)).get('exp')
        return int(exp - time.time()) if exp else None
    except (IndexError, ValueError, TypeError, AttributeError):
        return None


class HRMAuthClient:
    """Asks HRM who a token belongs to, and remembers the answer briefly."""

    @staticmethod
    def cache_key(token):
        import hashlib
        if not token:
            raise ValueError("Token cannot be empty")
        return f"{CACHE_PREFIX}{hashlib.sha256(token.encode('utf-8')).hexdigest()}"

    @staticmethod
    def _cache_ttl_for(token, ttl):
        """``ttl``, shortened so a cached validation never outlives the token."""
        remaining = _seconds_until_expiry(token)
        return ttl if remaining is None else min(ttl, remaining)

    @classmethod
    def validate_token(cls, token):
        """Return HRM's description of the token's owner.

        Raises :class:`AuthenticationError` -- 401 if HRM says the token is no
        good, 503 if HRM could not be asked.
        """
        if not token or not isinstance(token, str):
            raise ValueError("Token must be a non-empty string")

        auth_url = getattr(settings, 'HRM_AUTH_URL', None)
        if not auth_url:
            logger.error("HRM_AUTH_URL is not configured")
            raise AuthenticationError("Authentication service not configured", 503)

        cache_key = cls.cache_key(token)

        cached = _local_auth_cache.get(cache_key)
        if cached:
            return dict(cached)

        cached = cache.get(cache_key)
        if cached:
            _local_auth_cache.set(
                cache_key, cached, cls._cache_ttl_for(token, LOCAL_AUTH_CACHE_TTL)
            )
            return dict(cached)

        result = cls._ask_hrm(token, auth_url)

        ttl = cls._cache_ttl_for(token, getattr(settings, 'AUTH_CACHE_TTL', 300))
        if ttl > 0:
            cache.set(cache_key, result, ttl)
            _local_auth_cache.set(cache_key, result, min(ttl, LOCAL_AUTH_CACHE_TTL))

        logger.info(
            "Token validated for %s (id=%s)", result.get('username'), result.get('user_id')
        )
        return result

    @classmethod
    def _ask_hrm(cls, token, auth_url):
        """The uncached path: one mesh-signed POST to HRM."""
        # The body is signed, so it must be serialised once and both signed and
        # sent as those exact bytes. Re-serialising would change key order and
        # the signature would not verify.
        body = json.dumps({'token': token})
        headers = signed_headers(
            settings.SERVICE_AUTH_SECRET, settings.SERVICE_NAME, body
        )
        timeout = getattr(settings, 'AUTH_REQUEST_TIMEOUT', 15)

        try:
            response = get_session().post(
                auth_url, headers=headers, data=body, timeout=timeout, verify=True
            )
        except requests.exceptions.Timeout:
            logger.error("HRM token validation timed out after %ss", timeout)
            raise AuthenticationError("Authentication service timeout", 503)
        except requests.exceptions.ConnectionError as exc:
            logger.error("HRM token validation unreachable: %s", exc)
            raise AuthenticationError("Authentication service unavailable", 503)
        except requests.exceptions.RequestException as exc:
            logger.error("HRM token validation failed: %s", exc)
            raise AuthenticationError("Authentication service error", 503)

        return cls._interpret(response)

    @staticmethod
    def _interpret(response):
        """Turn HRM's reply into user data or the right kind of error.

        HRM answers a rejected token with 401 *and* with a 200 carrying
        ``valid: false``, depending on where in its view the rejection happened.
        Both mean the same thing to us and both must become a 401 -- treating
        the second as success is how a service ends up trusting a dict with no
        user in it.
        """
        if response.status_code == 401:
            try:
                message = response.json().get('error', 'Authentication failed')
            except ValueError:
                message = 'Authentication failed'
            raise AuthenticationError(message, 401)

        if response.status_code != 200:
            logger.error(
                "HRM token validation returned %s: %s",
                response.status_code, response.text[:200],
            )
            raise AuthenticationError("Authentication service error", 503)

        try:
            result = response.json()
        except ValueError:
            logger.error("HRM token validation returned invalid JSON")
            raise AuthenticationError("Authentication service returned invalid response", 503)

        if not isinstance(result, dict):
            raise AuthenticationError("Authentication service error", 503)

        if not result.get('valid'):
            raise AuthenticationError(result.get('error', 'Token validation failed'), 401)

        missing = [f for f in ('user_id', 'username') if f not in result]
        if missing:
            logger.error("HRM token validation response missing %s", missing)
            raise AuthenticationError("Authentication service returned incomplete data", 503)

        return result

    @classmethod
    def forget(cls, token):
        """Drop a cached validation. For logout and for tests.

        Only clears this process's local copy and the shared one; other
        processes keep theirs for up to ``LOCAL_AUTH_CACHE_TTL``.
        """
        key = cls.cache_key(token)
        _local_auth_cache.delete(key)
        cache.delete(key)
