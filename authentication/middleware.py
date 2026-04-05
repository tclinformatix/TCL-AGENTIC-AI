"""
HRM Authentication Middleware for Agentic AI

Extracts the Bearer JWT from the Authorization header, validates it via HRM,
and attaches an AgenticAIUser to request.user before the view is called.

Paths listed in SKIP_PATHS bypass validation entirely.
"""

import logging

from django.contrib.auth.models import AnonymousUser
from django.http import JsonResponse
from django.utils.deprecation import MiddlewareMixin

from authentication.client import AuthenticationError, HRMAuthClient
from authentication.models import AgenticAIUser

logger    = logging.getLogger(__name__)
auth_log  = logging.getLogger('erp.auth')   # reuse shared auth log channel


class HRMAuthenticationMiddleware(MiddlewareMixin):
    """
    Middleware that transparently authenticates every request against HRM.

    After this middleware runs, every view can rely on:
        request.user          – AgenticAIUser (authenticated) or AnonymousUser
        request.auth_method   – 'hrm_jwt' when authenticated
        request.auth_error    – AuthenticationError instance on failure
    """

    SKIP_PATHS = [
        '/admin/',
        '/health/',
        '/static/',
        '/media/',
        '/favicon.ico',
        '/robots.txt',
    ]

    def process_request(self, request):
        if self._should_skip(request.path):
            return None

        # If already authenticated (e.g. Django session for admin)
        if getattr(request, 'user', None) and getattr(request.user, 'is_authenticated', False):
            return None

        token = self._extract_token(request)

        if not token:
            request.user = AnonymousUser()
            auth_log.info(
                "No token — anonymous request",
                extra={
                    'event_type': 'auth_no_token',
                    'path': request.path,
                    'method': request.method,
                    'ip': self._client_ip(request),
                },
            )
            return None

        try:
            user_data    = HRMAuthClient.validate_token(token)
            request.user = AgenticAIUser(user_data)
            request.auth_method = 'hrm_jwt'

            auth_log.info(
                "Authenticated: %s",
                request.user.username,
                extra={
                    'event_type':  'auth_success',
                    'username':    request.user.username,
                    'user_id':     request.user.id,
                    'employee_id': request.user.employee_id,
                    'ip':          self._client_ip(request),
                    'path':        request.path,
                    'method':      request.method,
                },
            )

        except AuthenticationError as exc:
            request.user       = AnonymousUser()
            request.auth_error = exc
            auth_log.warning(
                "Auth failed: %s",
                exc.message,
                extra={
                    'event_type':  'auth_failed',
                    'reason':      exc.message,
                    'status_code': exc.status_code,
                    'ip':          self._client_ip(request),
                    'path':        request.path,
                    'method':      request.method,
                },
            )

        except Exception as exc:
            request.user       = AnonymousUser()
            request.auth_error = AuthenticationError("Authentication service error")
            auth_log.error(
                "Auth unexpected error: %s",
                exc,
                extra={
                    'event_type': 'auth_error',
                    'ip':         self._client_ip(request),
                    'path':       request.path,
                },
                exc_info=True,
            )

        return None

    # ------------------------------------------------------------------

    def _should_skip(self, path: str) -> bool:
        return any(path.startswith(p) for p in self.SKIP_PATHS)

    def _extract_token(self, request):
        auth = request.META.get('HTTP_AUTHORIZATION', '')
        if not auth.startswith('Bearer '):
            return None
        token = auth[7:].strip()
        return token or None

    def _client_ip(self, request) -> str:
        xff = request.META.get('HTTP_X_FORWARDED_FOR')
        if xff:
            return xff.split(',')[0].strip()
        return request.META.get('REMOTE_ADDR', 'unknown')


class AuthenticationExceptionMiddleware(MiddlewareMixin):
    """
    Converts unhandled AuthenticationError exceptions into JSON 401/503 responses.
    """

    def process_exception(self, request, exception):
        if not isinstance(exception, AuthenticationError):
            return None

        auth_log.error(
            "Auth exception: %s",
            exception.message,
            extra={
                'event_type':  'auth_exception',
                'status_code': exception.status_code,
                'path':        request.path,
                'method':      request.method,
                'ip':          self._client_ip(request),
            },
        )

        return JsonResponse(
            {'error': exception.message, 'code': 'AUTHENTICATION_FAILED'},
            status=exception.status_code,
        )

    def _client_ip(self, request) -> str:
        xff = request.META.get('HTTP_X_FORWARDED_FOR')
        if xff:
            return xff.split(',')[0].strip()
        return request.META.get('REMOTE_ADDR', 'unknown')
