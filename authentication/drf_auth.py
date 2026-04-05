"""
DRF Authentication backend for HRM JWT tokens.

Replaces DRF's default SessionAuthentication on protected API views.
Returns an AgenticAIUser instance so the request is treated as authenticated.
"""

import logging

from rest_framework import authentication, exceptions

from authentication.client import AuthenticationError, HRMAuthClient
from authentication.models import AgenticAIUser

logger = logging.getLogger(__name__)


class HRMJWTAuthentication(authentication.BaseAuthentication):
    """
    DRF authentication class that validates HRM Bearer tokens.

    Add to settings:
        REST_FRAMEWORK = {
            'DEFAULT_AUTHENTICATION_CLASSES': (
                'authentication.drf_auth.HRMJWTAuthentication',
                'rest_framework.authentication.SessionAuthentication',
            ),
        }
    """

    keyword = 'Bearer'

    def authenticate(self, request):
        auth_header = request.META.get('HTTP_AUTHORIZATION', '')
        if not auth_header:
            return None  # let other auth methods try

        token = self._extract_token(auth_header)
        if not token:
            return None

        try:
            user_data = HRMAuthClient.validate_token(token)
            user = AgenticAIUser(user_data)
            logger.debug("DRF auth OK for user: %s", user.username)
            return (user, token)
        except AuthenticationError as exc:
            logger.warning(
                "DRF auth failed: %s (status=%s) — ip=%s",
                exc.message, exc.status_code,
                request.META.get('REMOTE_ADDR', '?'),
            )
            raise exceptions.AuthenticationFailed(exc.message)
        except Exception as exc:
            logger.error("DRF auth unexpected error: %s", exc, exc_info=True)
            raise exceptions.AuthenticationFailed("Authentication service error")

    def _extract_token(self, auth_header: str):
        parts = auth_header.split()
        if len(parts) != 2 or parts[0].lower() != self.keyword.lower():
            return None
        return parts[1]

    def authenticate_header(self, request):
        return f'{self.keyword} realm="api"'
