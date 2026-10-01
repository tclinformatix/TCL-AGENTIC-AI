"""Calling HRM and ERP.

One class, two configured instances (:mod:`service_gateway.hrm` and
:mod:`service_gateway.erp`). Everything the agent will eventually do to the
rest of Nexora goes through here, which is why the security property lives here
rather than in each tool:

    **A call made for a person carries that person's token.**

``user_token`` is forwarded untouched alongside the mesh signature, so HRM and
ERP see the request as coming from *them*, apply their own permission checks,
and refuse exactly what they would refuse if the person had clicked the button
themselves. This service therefore cannot become a way around a permission --
not by accident, and not by a tool being written carelessly later. A call made
with no ``user_token`` is a service-context call and can only reach endpoints
that are legitimately service-wide.

Synchronous on purpose. The SSE view is async, so tool calls from inside a
generation go through ``asgiref.sync.sync_to_async``; a thread-pool hop is a
small price for sharing the exact request path -- and the exact test coverage --
that HRM and ERP already trust between themselves.
"""
import json
import logging
import time

import requests
from django.conf import settings

from authentication.signing import signed_headers

from .circuit import CircuitBreaker, CircuitOpen

logger = logging.getLogger('nexora_ai.gateway')


#: Keys that label a message rather than a field, so they are not repeated in
#: front of it.
_UNLABELLED = frozenset({'non_field_errors', 'detail', 'error', 'message', '__all__'})


def flatten_errors(payload, limit=400):
    """A DRF-style error body as one readable sentence, or ``''``.

    Handles the shapes HRM, ERP and this service's own serializers produce: a
    dict of field -> list of messages, nested dicts, and bare lists. ``raw``
    (see :meth:`ServiceClient._decode`) is skipped -- that is an HTML error
    page, not a reason.
    """
    parts = []

    def walk(value, label=''):
        if isinstance(value, dict):
            for key, inner in value.items():
                if key == 'raw':
                    continue
                key = str(key)
                walk(inner, '' if key in _UNLABELLED else key.replace('_', ' '))
        elif isinstance(value, (list, tuple)):
            for inner in value:
                walk(inner, label)
        elif value not in (None, ''):
            text = str(value).strip()
            if text:
                parts.append(f'{label}: {text}' if label else text)

    walk(payload)
    return '; '.join(parts)[:limit]


class ServiceError(Exception):
    """A call into the mesh did not produce a usable answer."""

    def __init__(self, message, status_code=None, service=None, payload=None):
        self.message = message
        self.status_code = status_code
        self.service = service
        self.payload = payload
        super().__init__(message)

    def __str__(self):
        return f"ServiceError({self.service}, {self.status_code}): {self.message}"


class ServiceUnavailable(ServiceError):
    """The service could not be reached, or its breaker is open."""


class ServiceClient:
    """An authenticated client for one sibling service."""

    #: Verbs that may be retried. A failed POST may have been applied on the
    #: far side before the connection dropped, so retrying one risks doing the
    #: thing twice -- approving a leave request twice, posting a voucher twice.
    #: Only the verbs that are safe to repeat are repeated.
    IDEMPOTENT_METHODS = frozenset({'GET', 'HEAD', 'OPTIONS'})

    def __init__(self, service_name, base_url_setting, pair_secret_setting=None):
        self.service_name = service_name
        self._base_url_setting = base_url_setting
        self._pair_secret_setting = pair_secret_setting
        self.breaker = CircuitBreaker.for_service(service_name)

    # -- configuration ----------------------------------------------------
    # Read from settings at call time rather than at import: Django's
    # ``override_settings`` is how the tests point these somewhere harmless,
    # and a value captured in __init__ would ignore it.

    @property
    def base_url(self):
        url = getattr(settings, self._base_url_setting, None)
        if not url:
            raise ServiceError(
                f"{self._base_url_setting} is not configured",
                service=self.service_name,
            )
        return url.rstrip('/')

    @property
    def source_service(self):
        return settings.SERVICE_NAME

    def secret_for(self, signing='shared'):
        """The secret to sign with.

        ``shared`` is the mesh-wide ``SERVICE_AUTH_SECRET``, which is what HRM's
        token-validation endpoint, HRM's ``ServiceAuthentication`` and ERP's
        ``sync_consumer`` all verify against. It is the default because it is
        what essentially every endpoint in the suite uses.

        ``pair`` is the per-direction secret used only by endpoints built on
        HRM's ``microservice_auth`` app, which verifies
        ``SERVICE_SECRET_<SOURCE>_TO_<TARGET>`` instead. Passing ``pair`` to an
        endpoint that wanted the shared secret produces a signature mismatch
        and a 401 that says nothing useful, so it is opt-in per call rather
        than a global mode.
        """
        if signing == 'pair':
            secret = getattr(settings, self._pair_secret_setting, None) if self._pair_secret_setting else None
            if not secret:
                raise ServiceError(
                    f"{self._pair_secret_setting} is not configured, but this call "
                    f"asked for pair signing",
                    service=self.service_name,
                )
            return secret
        return settings.SERVICE_AUTH_SECRET

    # -- requests ---------------------------------------------------------

    def request(self, method, endpoint, data=None, params=None, user_token=None,
                signing='shared', timeout=None, headers=None, retries=None):
        """Make one signed call and return the decoded JSON body.

        ``user_token`` is the calling person's HRM JWT. Pass it for anything
        done on someone's behalf; omit it only for genuinely service-wide calls.

        ``retries`` overrides ``SERVICE_REQUEST_RETRIES`` for this call. Pass
        ``0`` when somebody is waiting on the answer in real time: the default
        turns one 20-second timeout into three plus backoff, which is the right
        trade for a background job and the wrong one for a call made while a
        chat reply is being assembled.
        """
        method = method.upper()
        url = f"{self.base_url}{endpoint if endpoint.startswith('/') else '/' + endpoint}"

        # Serialise once. The body is inside the signature, so the bytes signed
        # and the bytes sent have to be the same bytes -- re-serialising the
        # same dict is not guaranteed to produce them.
        body = '' if data is None else json.dumps(data)

        attempts = 1
        if method in self.IDEMPOTENT_METHODS:
            allowed = (
                getattr(settings, 'SERVICE_REQUEST_RETRIES', 2)
                if retries is None else retries
            )
            attempts += max(0, allowed)

        last_error = None
        for attempt in range(attempts):
            try:
                return self._attempt(
                    method, url, endpoint, body, params, user_token, signing, timeout, headers
                )
            except ServiceUnavailable as exc:
                last_error = exc
                if attempt + 1 < attempts:
                    # Back off a little before trying again, so a service that
                    # is briefly overloaded is not hit three times in 30ms.
                    time.sleep(0.25 * (2 ** attempt))
                    continue
                raise
        raise last_error

    def _attempt(self, method, url, endpoint, body, params, user_token, signing, timeout, headers):
        try:
            self.breaker.before_call()
        except CircuitOpen as exc:
            logger.warning("Breaker open for %s; refusing %s %s", self.service_name, method, endpoint)
            raise ServiceUnavailable(str(exc), status_code=503, service=self.service_name)

        # The signature covers the timestamp, so headers are rebuilt per
        # attempt: a retry that reused the first attempt's timestamp would
        # eventually fall outside the freshness window and be refused.
        request_headers = signed_headers(
            self.secret_for(signing), self.source_service, body,
            extra=headers, user_token=user_token,
        )

        connect_timeout = getattr(settings, 'SERVICE_CONNECT_TIMEOUT', 5)
        read_timeout = timeout or getattr(settings, 'SERVICE_REQUEST_TIMEOUT', 20)

        started = time.monotonic()
        try:
            response = requests.request(
                method, url,
                headers=request_headers,
                data=body or None,
                params=params,
                timeout=(connect_timeout, read_timeout),
            )
        except requests.exceptions.RequestException as exc:
            self.breaker.record_failure()
            logger.warning("%s %s %s unreachable: %s", self.service_name, method, endpoint, exc)
            raise ServiceUnavailable(
                f"{self.service_name} is not reachable", status_code=503, service=self.service_name
            )

        duration_ms = int((time.monotonic() - started) * 1000)

        # A 5xx is the service failing and counts toward the breaker. A 4xx is
        # the service working correctly and telling us we asked wrongly --
        # counting those would open the breaker over a permission denial and
        # take down the healthy service for everyone.
        if response.status_code >= 500:
            self.breaker.record_failure()
            logger.warning(
                "%s %s %s returned %s in %sms",
                self.service_name, method, endpoint, response.status_code, duration_ms,
            )
            raise ServiceUnavailable(
                f"{self.service_name} returned {response.status_code}",
                status_code=response.status_code, service=self.service_name,
            )

        self.breaker.record_success()

        if response.status_code >= 400:
            payload = self._decode(response)
            logger.info(
                "%s %s %s refused with %s in %sms",
                self.service_name, method, endpoint, response.status_code, duration_ms,
            )
            raise ServiceError(
                self._error_message(payload, response),
                status_code=response.status_code,
                service=self.service_name,
                payload=payload,
            )

        logger.info(
            "%s %s %s -> %s in %sms",
            self.service_name, method, endpoint, response.status_code, duration_ms,
        )
        return self._decode(response)

    @staticmethod
    def _decode(response):
        if not response.content:
            return {}
        try:
            return response.json()
        except ValueError:
            return {'raw': response.text[:2000]}

    @staticmethod
    def _error_message(payload, response):
        if isinstance(payload, dict):
            for key in ('detail', 'error', 'message'):
                value = payload.get(key)
                if isinstance(value, str) and value:
                    return value
            # A serializer's field errors -- ``{"quantity": ["Must be > 0"]}``,
            # ``{"non_field_errors": [...]}``. The far side said exactly what
            # was wrong; reducing that to a status code is what left users
            # reading "Request failed with status 400".
            flattened = flatten_errors(payload)
            if flattened:
                return flattened
        elif isinstance(payload, list):
            flattened = flatten_errors(payload)
            if flattened:
                return flattened
        return f"Request failed with status {response.status_code}"

    # -- verbs ------------------------------------------------------------

    def get(self, endpoint, **kwargs):
        return self.request('GET', endpoint, **kwargs)

    def post(self, endpoint, data=None, **kwargs):
        return self.request('POST', endpoint, data=data, **kwargs)

    def put(self, endpoint, data=None, **kwargs):
        return self.request('PUT', endpoint, data=data, **kwargs)

    def patch(self, endpoint, data=None, **kwargs):
        return self.request('PATCH', endpoint, data=data, **kwargs)

    def delete(self, endpoint, **kwargs):
        return self.request('DELETE', endpoint, **kwargs)
