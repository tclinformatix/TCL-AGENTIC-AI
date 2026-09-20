"""Resolve the caller before the view runs.

DRF would authenticate on its own, but only inside a DRF view. Doing it in
middleware means plain Django views, the SSE streaming view and DRF views all
agree about who is calling, and that ``request.user`` means the same thing
everywhere. :class:`authentication.drf_auth.HRMJWTAuthentication` recognises
the work done here and does not repeat it.

Authentication failure is deliberately *not* an error at this stage: the
request continues as anonymous with the reason recorded on it, and whatever the
view's permission class is gets to decide. A middleware that returned 401 here
would also 401 the health endpoint and the admin login.
"""
import logging

from django.contrib.auth.models import AnonymousUser
from django.http import JsonResponse
from django.utils.deprecation import MiddlewareMixin

from .client import AuthenticationError, HRMAuthClient
from .models import NexoraUser

logger = logging.getLogger('nexora_ai.auth')

# Paths that never carry a Nexora identity, and for which asking HRM would be
# pure latency: Django's own admin and static files, and the health endpoints
# a load balancer polls every few seconds.
SKIP_PREFIXES = (
    '/admin/',
    '/health',
    '/static/',
    '/media_files/',
    '/favicon.ico',
    '/robots.txt',
)


class HRMAuthenticationMiddleware(MiddlewareMixin):
    """Attach a :class:`NexoraUser` to the request, when there is one to attach."""

    def process_request(self, request):
        if request.path.startswith(SKIP_PREFIXES):
            return None

        # A session already authenticated by Django (admin) stays as it is.
        if getattr(getattr(request, 'user', None), 'is_authenticated', False):
            return None

        token = self._extract_token(request)
        if not token:
            request.user = AnonymousUser()
            return None

        try:
            user_data = dict(HRMAuthClient.validate_token(token))
        except AuthenticationError as exc:
            request.user = AnonymousUser()
            request.auth_error = exc
            logger.warning(
                "Authentication failed: %s (%s) path=%s ip=%s",
                exc.message, exc.status_code, request.path, self._client_ip(request),
            )
            return None
        except Exception:
            # An unexpected failure here must not take the request down; the
            # view's permission class will refuse an anonymous caller anyway.
            request.user = AnonymousUser()
            request.auth_error = AuthenticationError("Authentication service error", 503)
            logger.exception("Unexpected error authenticating %s", request.path)
            return None

        user_data['_token'] = token
        request.user = NexoraUser(user_data)
        request.auth_method = 'hrm_jwt'
        return None

    @staticmethod
    def _extract_token(request):
        header = request.META.get('HTTP_AUTHORIZATION', '')
        if not header:
            return None
        parts = header.split()
        if len(parts) != 2 or parts[0].lower() != 'bearer':
            return None
        return parts[1]

    @staticmethod
    def _client_ip(request):
        forwarded = request.META.get('HTTP_X_FORWARDED_FOR', '')
        if forwarded:
            return forwarded.split(',')[0].strip()
        return request.META.get('REMOTE_ADDR', 'unknown')


class AuthenticationExceptionMiddleware(MiddlewareMixin):
    """Turn an auth failure into an answer the frontend can act on.

    A 401 and a 503 mean very different things to a browser: the first should
    send someone back to log in, the second should show "try again shortly" and
    keep their draft message. Without the ``code`` field the frontend cannot
    tell them apart, and the usual outcome is logging users out because HRM had
    a slow minute.
    """

    def process_response(self, request, response):
        if response.status_code != 401:
            return response

        error = getattr(request, 'auth_error', None)
        if error is None:
            return response

        return JsonResponse(
            {
                'error': error.message,
                'code': 'AUTH_SERVICE_UNAVAILABLE' if error.status_code == 503 else 'AUTH_FAILED',
            },
            status=error.status_code,
        )
