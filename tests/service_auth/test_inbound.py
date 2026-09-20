"""HRM and ERP calling us.

Exercised through the real ``/api/service/ping/`` endpoint rather than by
calling the authentication class directly, so the test covers what a request
actually goes through: URL routing, DRF's authentication, and the permission
class. A unit test of the class alone would keep passing if the endpoint were
accidentally left open.
"""
import json
import time

from django.test import TestCase
from django.urls import reverse

from tests.service_auth.reference import hrm_expected_signature

SECRET = 'test-shared-mesh-secret'


class InboundServiceAuthTests(TestCase):

    def setUp(self):
        self.url = reverse('service_gateway:ping')

    def signed_post(self, body=None, service='hrm', secret=SECRET,
                    timestamp=None, signature=None):
        payload = json.dumps(body if body is not None else {})
        timestamp = timestamp or str(int(time.time()))
        if signature is None:
            signature = hrm_expected_signature(secret, service, timestamp, payload)
        return self.client.post(
            self.url, data=payload, content_type='application/json',
            HTTP_X_SERVICE_NAME=service,
            HTTP_X_TIMESTAMP=timestamp,
            HTTP_X_SERVICE_SIGNATURE=signature,
        )

    # -- the happy path ---------------------------------------------------

    def test_correctly_signed_request_is_accepted(self):
        response = self.signed_post()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['caller'], 'hrm')

    def test_erp_is_accepted_too(self):
        response = self.signed_post(service='erp_service')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['caller'], 'erp_service')

    def test_signature_covers_a_non_empty_body(self):
        response = self.signed_post(body={'hello': 'world', 'n': 42})
        self.assertEqual(response.status_code, 200)

    # -- the ways in which it must fail -----------------------------------

    def test_unsigned_request_is_refused(self):
        response = self.client.post(self.url, data='{}', content_type='application/json')
        self.assertIn(response.status_code, (401, 403))

    def test_wrong_secret_is_refused(self):
        response = self.signed_post(secret='not-the-shared-secret')
        self.assertEqual(response.status_code, 401)

    def test_unlisted_service_is_refused_even_with_a_valid_signature(self):
        # Signed correctly, but with a name that is not in ALLOWED_SERVICES.
        # The allowlist has to be an independent gate, not a formality.
        response = self.signed_post(service='some_other_service')
        self.assertEqual(response.status_code, 401)

    def test_missing_signature_header_is_refused(self):
        response = self.client.post(
            self.url, data='{}', content_type='application/json',
            HTTP_X_SERVICE_NAME='hrm',
            HTTP_X_TIMESTAMP=str(int(time.time())),
        )
        self.assertEqual(response.status_code, 401)

    def test_missing_timestamp_header_is_refused(self):
        response = self.client.post(
            self.url, data='{}', content_type='application/json',
            HTTP_X_SERVICE_NAME='hrm',
            HTTP_X_SERVICE_SIGNATURE='deadbeef',
        )
        self.assertEqual(response.status_code, 401)

    def test_replayed_request_is_refused_once_it_is_stale(self):
        # A captured request, signed perfectly, played back an hour later.
        old = str(int(time.time()) - 3600)
        response = self.signed_post(timestamp=old)
        self.assertEqual(response.status_code, 401)

    def test_future_timestamp_is_refused(self):
        future = str(int(time.time()) + 3600)
        response = self.signed_post(timestamp=future)
        self.assertEqual(response.status_code, 401)

    def test_tampered_body_is_refused(self):
        # Sign one body, send another: the classic attack the body-in-signature
        # rule exists to stop.
        timestamp = str(int(time.time()))
        signature = hrm_expected_signature(SECRET, 'hrm', timestamp, '{"amount": 10}')
        response = self.client.post(
            self.url, data='{"amount": 100000}', content_type='application/json',
            HTTP_X_SERVICE_NAME='hrm',
            HTTP_X_TIMESTAMP=timestamp,
            HTTP_X_SERVICE_SIGNATURE=signature,
        )
        self.assertEqual(response.status_code, 401)

    def test_refusal_does_not_say_which_check_failed(self):
        # An attacker who learns that only the *signature* was wrong has
        # learned that the name and timestamp were right.
        wrong_secret = self.signed_post(secret='wrong')
        unlisted = self.signed_post(service='nobody')
        self.assertEqual(
            wrong_secret.json().get('detail'), unlisted.json().get('detail'),
        )


class InboundEventTests(TestCase):

    def setUp(self):
        self.url = reverse('service_gateway:events')

    def post_event(self, payload):
        body = json.dumps(payload)
        timestamp = str(int(time.time()))
        return self.client.post(
            self.url, data=body, content_type='application/json',
            HTTP_X_SERVICE_NAME='hrm',
            HTTP_X_TIMESTAMP=timestamp,
            HTTP_X_SERVICE_SIGNATURE=hrm_expected_signature(SECRET, 'hrm', timestamp, body),
        )

    def test_unknown_event_is_acknowledged_not_refused(self):
        # A sibling must not retry and dead-letter a message we simply do not
        # care about.
        response = self.post_event({'event_type': 'something.we.ignore'})
        self.assertEqual(response.status_code, 202)
        self.assertFalse(response.json()['handled'])

    def test_event_without_a_type_is_a_bad_request(self):
        response = self.post_event({'data': {}})
        self.assertEqual(response.status_code, 400)

    def test_unsigned_event_is_refused(self):
        response = self.client.post(
            self.url, data='{"event_type":"x"}', content_type='application/json',
        )
        self.assertIn(response.status_code, (401, 403))


class UserTokenCannotReachServiceEndpointsTests(TestCase):
    """A person's token must not open a service-only door.

    ``IsAuthenticated`` would accept both a user and a service, which is why
    these endpoints use ``IsMeshService`` instead. This is the test that would
    fail if someone relaxed it.
    """

    def test_a_valid_user_token_is_still_refused(self):
        # The token validates perfectly -- this is a real, logged-in person --
        # and the service endpoint still says no, because being a user is not
        # being a service.
        from unittest import mock
        patched = mock.patch('authentication.middleware.HRMAuthClient.validate_token')
        with patched as validate:
            validate.return_value = {
                'valid': True, 'user_id': 1, 'username': 'someone',
                'permissions': [], 'groups': [],
            }
            response = self.client.post(
                reverse('service_gateway:ping'), data='{}',
                content_type='application/json',
                HTTP_AUTHORIZATION='Bearer a-perfectly-good-user-jwt',
            )
        self.assertIn(response.status_code, (401, 403))
        self.assertNotEqual(response.status_code, 200)
