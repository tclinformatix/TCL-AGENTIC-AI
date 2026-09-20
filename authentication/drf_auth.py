"""DRF authentication for the two kinds of caller this service has."""
import logging

from rest_framework import authentication, exceptions

from .client import AuthenticationError, HRMAuthClient
from .models import NexoraUser
from .service_auth import ServiceAuthentication

logger = logging.getLogger('nexora_ai.auth')


class HRMJWTAuthentication(authentication.BaseAuthentication):
    """Authenticate a person by the HRM JWT they already hold.

    Returns ``None`` rather than raising when there is no Bearer header at all,
    which is what lets other authentication classes further down the list get
    their turn. It raises only when a token was offered and was not good.
    """

    keyword = 'Bearer'

    def authenticate(self, request):
        token = self.extract_token(request.META.get('HTTP_AUTHORIZATION', ''))
        if not token:
            return None

        # HRMAuthenticationMiddleware has already validated this exact header
        # for this exact request. Validating again would repeat the cache round
        # trip -- or, on a miss, the HTTP call to HRM -- for no new information.
        django_request = getattr(request, '_request', request)
        if (getattr(django_request, 'auth_method', None) == 'hrm_jwt'
                and isinstance(getattr(django_request, 'user', None), NexoraUser)):
            return (django_request.user, token)

        try:
            user_data = dict(HRMAuthClient.validate_token(token))
        except AuthenticationError as exc:
            logger.warning(
                "DRF authentication failed: %s (%s) path=%s",
                exc.message, exc.status_code, request.path,
            )
            raise exceptions.AuthenticationFailed(exc.message)
        except Exception:
            logger.exception("Unexpected error during DRF authentication")
            raise exceptions.AuthenticationFailed("Authentication service error")

        user_data['_token'] = token
        return (NexoraUser(user_data), token)

    def extract_token(self, auth_header):
        if not auth_header:
            return None
        parts = auth_header.split()
        if len(parts) != 2 or parts[0].lower() != self.keyword.lower():
            return None
        return parts[1]

    def authenticate_header(self, request):
        return f'{self.keyword} realm="api"'


class ServiceOrUserAuthentication(authentication.BaseAuthentication):
    """Accept either a signed sibling service or a person's token.

    Order matters and is not arbitrary: a mesh call from HRM may *also* carry a
    forwarded user token, and in that case the request is a service call made
    on someone's behalf. Checking the signature first means such a request is
    attributed to the service that vouched for it, and the view can still read
    the user token if it needs to.
    """

    def __init__(self):
        self.service_auth = ServiceAuthentication()
        self.user_auth = HRMJWTAuthentication()

    def authenticate(self, request):
        result = self.service_auth.authenticate(request)
        if result is not None:
            return result
        return self.user_auth.authenticate(request)

    def authenticate_header(self, request):
        return 'Bearer realm="api", Service realm="api"'
