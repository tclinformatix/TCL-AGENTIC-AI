"""Asking HRM what a person is allowed to do.

Nexora AI has no permission tables, for the same reason it has no user table:
HRM owns both, and a second copy of either is a second answer waiting to
disagree with the first. So the question goes over a mesh-signed request to
HRM's ``permission-check`` endpoint, and the answer is cached the same way a
token validation is:

    per-process LocalTTLCache   ~30s   a dict lookup
        |  miss
    Redis                       ~5min  one round trip, shared by all processes
        |  miss
    HRM                                one signed HTTP call

There is one addition over :mod:`authentication.client`. A token validation is
the first thing every request does, so if HRM is unreachable the request is
already a 503 and there is nothing to decide. A permission check is the
*second* thing, and the validation it follows may well have been served from
cache while HRM was down -- which would turn a brief HRM blip into "you no
longer have access to the assistant" for everyone whose grant had just aged
out. So the last answer HRM gave is also kept under a longer grace key and
used, with a warning, only when HRM cannot be reached at all.

The grace copy is not a weakening of the gate: it can only repeat something
HRM actually said, it expires, and a *revocation* made while HRM is down is
picked up the moment HRM answers again.
"""
import json
import logging

import requests
from django.conf import settings
from django.core.cache import cache

from .http_session import get_session
from .local_cache import LocalTTLCache
from .signing import signed_headers

logger = logging.getLogger('nexora_ai.auth')

# The window in which a permission revoked in HRM is still honoured by an
# already-warm process. Deliberately the same shape as the auth cache.
LOCAL_PERMISSION_CACHE_TTL = 30
_local_permission_cache = LocalTTLCache(maxsize=4096, ttl=LOCAL_PERMISSION_CACHE_TTL)

CACHE_PREFIX = 'nexora_ai_perm:'
GRACE_PREFIX = 'nexora_ai_perm_grace:'

# How long a last-known answer stays usable while HRM is unreachable.
GRACE_TTL = 3600

CHECK_PATH = '/api/service_permission/permission-check/check-permission/'


class PermissionCheckError(Exception):
    """HRM could not be asked. Never means "no" -- only "we do not know"."""

    def __init__(self, message, status_code=503):
        self.message = message
        self.status_code = status_code
        super().__init__(message)


def _identifier(user):
    """What to call this person when asking HRM about them.

    HRM's ``_resolve_user`` tries username, then employee id, then an *integer*
    pk. Its user pk is a UUID, so ``int(identifier)`` raises and the lookup
    returns None -- passing ``user.id`` here would deny every request without
    ever saying why. Username and employee id are the two that actually
    resolve.
    """
    return getattr(user, 'username', None) or getattr(user, 'employee_id', None)


class HRMPermissionClient:
    """Does this person hold ``feature:action``?"""

    @staticmethod
    def cache_key(prefix, identifier, feature, action, company_id):
        return f'{prefix}{identifier}:{feature}:{action}:{company_id or "-"}'

    @classmethod
    def has_feature(cls, user, feature, action='view'):
        """True if HRM says the user holds the pair. Raises if HRM cannot say.

        Superusers short-circuit because HRM answers True for them
        unconditionally; skipping the call changes no outcome, only latency.
        """
        if getattr(user, 'is_superuser', False):
            return True

        identifier = _identifier(user)
        if not identifier:
            # Nothing HRM could look up. Deny rather than ask, and say so --
            # this is a bug in whatever built the user, not a permission state.
            logger.error("Permission check for a user with no username or employee id")
            return False

        company_id = getattr(user, 'company_reference_id', None)
        key = cls.cache_key(CACHE_PREFIX, identifier, feature, action, company_id)

        cached = _local_permission_cache.get(key)
        if cached is not None:
            return cached

        cached = cache.get(key)
        if cached is not None:
            _local_permission_cache.set(key, cached, LOCAL_PERMISSION_CACHE_TTL)
            return cached

        grace_key = cls.cache_key(GRACE_PREFIX, identifier, feature, action, company_id)

        try:
            granted = cls._ask_hrm(identifier, feature, action, company_id)
        except PermissionCheckError:
            last_known = cache.get(grace_key)
            if last_known is None:
                raise
            logger.warning(
                "HRM unreachable for %s on %s:%s; using its last answer (%s)",
                identifier, feature, action, last_known,
            )
            return last_known

        ttl = getattr(settings, 'PERMISSION_CACHE_TTL', 300)
        cache.set(key, granted, ttl)
        cache.set(grace_key, granted, GRACE_TTL)
        _local_permission_cache.set(key, granted, min(ttl, LOCAL_PERMISSION_CACHE_TTL))
        return granted

    @classmethod
    def _ask_hrm(cls, identifier, feature, action, company_id):
        """The uncached path: one mesh-signed POST to HRM."""
        base = (getattr(settings, 'HRM_BASE_URL', '') or '').rstrip('/')
        if not base:
            raise PermissionCheckError('HRM_BASE_URL is not configured')

        # Serialised once: these exact bytes are both signed and sent, because
        # re-serialising can reorder keys and break the signature.
        body = json.dumps({
            'user_id': identifier,
            'feature_name': feature,
            'action_name': action,
            'company_id': company_id,
        })
        headers = signed_headers(
            settings.SERVICE_AUTH_SECRET, settings.SERVICE_NAME, body
        )
        timeout = getattr(settings, 'AUTH_REQUEST_TIMEOUT', 15)

        try:
            response = get_session().post(
                base + CHECK_PATH, headers=headers, data=body, timeout=timeout, verify=True
            )
        except requests.exceptions.Timeout:
            raise PermissionCheckError('Permission service timeout')
        except requests.exceptions.ConnectionError as exc:
            logger.error("HRM permission check unreachable: %s", exc)
            raise PermissionCheckError('Permission service unavailable')
        except requests.exceptions.RequestException as exc:
            logger.error("HRM permission check failed: %s", exc)
            raise PermissionCheckError('Permission service error')

        return cls._interpret(response, identifier, feature, action)

    @staticmethod
    def _interpret(response, identifier, feature, action):
        """Turn HRM's reply into a boolean, or refuse to guess.

        A 404 is the one non-200 that is an answer rather than a failure: HRM
        could not find the user, which is a definite "no", not an outage.
        """
        if response.status_code == 404:
            logger.warning("HRM does not know user %s; denying %s:%s",
                           identifier, feature, action)
            return False

        if response.status_code != 200:
            logger.error("HRM permission check returned %s: %s",
                         response.status_code, response.text[:200])
            raise PermissionCheckError('Permission service error')

        try:
            payload = response.json()
        except ValueError:
            raise PermissionCheckError('Permission service returned invalid response')

        if not isinstance(payload, dict) or 'has_permission' not in payload:
            # Absent is not False. A response we cannot read must not be
            # allowed to look like a denial and get cached as one.
            logger.error("HRM permission check response missing has_permission: %r", payload)
            raise PermissionCheckError('Permission service returned incomplete data')

        return bool(payload['has_permission'])

    @classmethod
    def forget(cls, user, feature, action='view'):
        """Drop a cached answer. For tests, and for a grant that must land now."""
        identifier = _identifier(user)
        company_id = getattr(user, 'company_reference_id', None)
        key = cls.cache_key(CACHE_PREFIX, identifier, feature, action, company_id)
        _local_permission_cache.delete(key)
        cache.delete(key)
        cache.delete(cls.cache_key(GRACE_PREFIX, identifier, feature, action, company_id))
