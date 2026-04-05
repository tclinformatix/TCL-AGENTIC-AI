"""
HRM Authentication Client for Agentic AI Service

Validates HRM JWT tokens by calling HRM's service token-validation endpoint.
Uses HMAC-SHA256 request signing and Redis caching.

Flow:
  1. Check Redis cache  (key: agentic_ai_auth:<sha256(token)>)
  2. On miss → POST signed request to HRM_AUTH_URL
  3. Cache successful result for AUTH_CACHE_TTL seconds
  4. Return structured user dict or raise AuthenticationError
"""

import hashlib
import hmac
import json
import logging
import time

import requests
from django.conf import settings
from django.core.cache import cache

logger = logging.getLogger(__name__)


class AuthenticationError(Exception):
    """
    Raised when authentication fails for any reason.

    Attributes:
        message    – human-readable description
        status_code – HTTP status code (401 / 503 / 500)
    """

    def __init__(self, message: str, status_code: int = 401):
        self.message = message
        self.status_code = status_code
        super().__init__(self.message)

    def __str__(self):
        return f"AuthenticationError({self.status_code}): {self.message}"


class HRMAuthClient:
    """
    Validates HRM JWT tokens on behalf of the Agentic AI service.

    Required Django settings:
        HRM_AUTH_URL          – HRM token validation endpoint URL
        SERVICE_NAME          – this service's name ('agentic_ai')
        SERVICE_AUTH_SECRET   – shared HMAC secret
        AUTH_REQUEST_TIMEOUT  – seconds before request times out
        AUTH_CACHE_TTL        – seconds to cache a valid token result
    """

    CACHE_PREFIX = 'agentic_ai_auth'

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _generate_signature(service_name: str, timestamp: str, body: str) -> str:
        """HMAC-SHA256 over "service_name:timestamp:body"."""
        secret = getattr(settings, 'SERVICE_AUTH_SECRET', None)
        if not secret:
            raise AttributeError("SERVICE_AUTH_SECRET is not configured")

        message = f"{service_name}:{timestamp}:{body}"
        return hmac.new(
            secret.encode('utf-8'),
            message.encode('utf-8'),
            hashlib.sha256,
        ).hexdigest()

    @classmethod
    def _cache_key(cls, token: str) -> str:
        if not token:
            raise ValueError("Token must not be empty")
        token_hash = hashlib.sha256(token.encode('utf-8')).hexdigest()
        return f"{cls.CACHE_PREFIX}:{token_hash}"

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    @classmethod
    def validate_token(cls, token: str) -> dict:
        """
        Validate a HRM JWT token and return the user data dict.

        Returns dict with keys: valid, user_id, username, email,
        employee_id, company_reference_id, location_reference_id,
        is_admin, is_blocked, is_verified, is_active, is_staff,
        is_superuser, permissions, groups.

        Raises AuthenticationError on any failure.
        """
        if not token or not isinstance(token, str):
            raise ValueError("Token must be a non-empty string")

        auth_url = getattr(settings, 'HRM_AUTH_URL', None)
        if not auth_url:
            logger.error("HRM_AUTH_URL is not configured")
            raise AuthenticationError("Authentication service not configured", 503)

        # --- cache check ---
        cache_key = cls._cache_key(token)
        cached = cache.get(cache_key)
        if cached:
            logger.debug("Auth cache hit for user: %s", cached.get('username', '?'))
            return cached

        logger.debug("Auth cache miss — calling HRM service")

        # --- build signed request ---
        try:
            timestamp = str(time.time())
            body      = json.dumps({"token": token})
            signature = cls._generate_signature(
                settings.SERVICE_NAME, timestamp, body
            )
            headers = {
                'Content-Type':      'application/json',
                'X-Service-Name':    settings.SERVICE_NAME,
                'X-Service-Signature': signature,
                'X-Timestamp':       timestamp,
                'User-Agent':        f'{settings.SERVICE_NAME}-AuthClient/1.0',
            }
        except Exception as exc:
            logger.error("Failed to build auth request: %s", exc)
            raise AuthenticationError("Request preparation failed", 500)

        # --- send request ---
        timeout = getattr(settings, 'AUTH_REQUEST_TIMEOUT', 10)
        try:
            response = requests.post(
                auth_url,
                headers=headers,
                data=body,
                timeout=timeout,
                verify=True,
            )
        except requests.exceptions.Timeout:
            logger.error("HRM auth request timed out after %ss", timeout)
            raise AuthenticationError("Authentication service timeout", 503)
        except requests.exceptions.ConnectionError as exc:
            logger.error("HRM auth connection error: %s", exc)
            raise AuthenticationError("Authentication service unavailable", 503)
        except requests.exceptions.RequestException as exc:
            logger.error("HRM auth request error: %s", exc)
            raise AuthenticationError("Authentication service error", 503)

        # --- process response ---
        try:
            if response.status_code == 200:
                try:
                    result = response.json()
                except json.JSONDecodeError:
                    raise AuthenticationError(
                        "Authentication service returned invalid JSON", 503
                    )

                if not isinstance(result, dict):
                    raise AuthenticationError("Unexpected response format", 503)

                if result.get('valid'):
                    for field in ('user_id', 'username'):
                        if field not in result:
                            raise AuthenticationError(
                                f"HRM response missing required field: {field}", 503
                            )
                    ttl = getattr(settings, 'AUTH_CACHE_TTL', 300)
                    cache.set(cache_key, result, ttl)
                    logger.info(
                        "Token validated for user: %s (id=%s)",
                        result.get('username'), result.get('user_id'),
                    )
                    return result

                error_msg = result.get('error', 'Token validation failed')
                logger.warning("Token invalid: %s", error_msg)
                raise AuthenticationError(error_msg, 401)

            elif response.status_code == 401:
                try:
                    error_msg = response.json().get('error', 'Authentication failed')
                except json.JSONDecodeError:
                    error_msg = 'Authentication failed'
                logger.warning("HRM returned 401: %s", error_msg)
                raise AuthenticationError(error_msg, 401)

            else:
                logger.error(
                    "HRM service error %s: %s",
                    response.status_code, response.text[:200],
                )
                raise AuthenticationError("Authentication service error", 503)

        except AuthenticationError:
            raise
        except Exception as exc:
            logger.error("Unexpected error processing HRM response: %s", exc, exc_info=True)
            raise AuthenticationError("Authentication processing error", 503)

    @classmethod
    def invalidate_token(cls, token: str) -> None:
        """Remove a token's cache entry (e.g. after logout)."""
        try:
            cache.delete(cls._cache_key(token))
        except Exception:
            pass
