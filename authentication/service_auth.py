"""Authenticating a sibling service that is calling *us*.

The mirror image of :mod:`service_gateway.client`. HRM and ERP reach this
service the same way it reaches them -- three headers and an HMAC over the body
-- and this is where that is checked.

Four things must all hold, and the order is chosen so the cheap checks run
first and the expensive one runs on a request that has already earned it:

1. all three headers present,
2. the named service is one we accept at all,
3. the timestamp is within tolerance,
4. the signature matches.

A request failing any of them is refused with a message that does not say which
-- an attacker learning that their *signature* was the only wrong part has
learned something worth knowing.
"""
import logging

from django.conf import settings
from rest_framework import authentication, exceptions

from .models import ServiceIdentity
from .signing import (
    HEADER_SERVICE,
    HEADER_SIGNATURE,
    HEADER_TIMESTAMP,
    read_header,
    timestamp_is_fresh,
    verify,
)

logger = logging.getLogger('nexora_ai.auth')


class ServiceAuthentication(authentication.BaseAuthentication):
    """DRF authentication for inbound mesh requests.

    Returns ``None`` when there is no ``X-Service-Name`` header -- this is not
    a mesh request, so some other class should handle it. Once that header is
    present the request is claiming to be a service, and anything short of a
    complete, valid claim is a failure rather than a pass to the next class.
    """

    def authenticate(self, request):
        service_name = read_header(request, HEADER_SERVICE)
        if not service_name:
            return None

        signature = read_header(request, HEADER_SIGNATURE)
        timestamp = read_header(request, HEADER_TIMESTAMP)
        if not signature or not timestamp:
            logger.warning("Mesh request from %s missing headers", service_name)
            raise exceptions.AuthenticationFailed("Invalid service credentials")

        allowed = getattr(settings, 'ALLOWED_SERVICES', [])
        if service_name not in allowed:
            logger.warning(
                "Mesh request from unlisted service %r (allowed: %s)", service_name, allowed
            )
            raise exceptions.AuthenticationFailed("Invalid service credentials")

        tolerance = getattr(settings, 'SERVICE_AUTH_TIMESTAMP_WINDOW', 300)
        if not timestamp_is_fresh(timestamp, tolerance):
            logger.warning("Mesh request from %s outside the timestamp window", service_name)
            raise exceptions.AuthenticationFailed("Invalid service credentials")

        try:
            body = request.body.decode('utf-8')
        except (UnicodeDecodeError, AttributeError):
            logger.warning("Mesh request from %s has an undecodable body", service_name)
            raise exceptions.AuthenticationFailed("Invalid service credentials")

        if not verify(settings.SERVICE_AUTH_SECRET, service_name, timestamp, body, signature):
            logger.warning("Mesh request from %s failed signature verification", service_name)
            raise exceptions.AuthenticationFailed("Invalid service credentials")

        logger.info("Mesh request authenticated from %s to %s", service_name, request.path)

        identity = ServiceIdentity(service_name)
        # Put it on the underlying Django request too: middleware and plain
        # views read ``request.service_name``, and DRF's request wrapper is not
        # what they are holding.
        django_request = getattr(request, '_request', request)
        request.service_name = service_name
        django_request.service_name = service_name
        return (identity, 'service')

    def authenticate_header(self, request):
        return 'Service realm="api"'
