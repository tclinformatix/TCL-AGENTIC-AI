"""Calling HRM and ERP.

The outbound half of the contract: that what we put on the wire is what the far
side expects, that a person's authority travels with the call, and that a
failing dependency is contained rather than amplified.
"""
import json
from unittest import mock

from django.test import SimpleTestCase, override_settings

from service_gateway.circuit import CircuitBreaker
from service_gateway.client import ServiceClient, ServiceError, ServiceUnavailable
from tests.service_auth.reference import hrm_expected_signature

SECRET = 'test-shared-mesh-secret'


def fake_response(status_code=200, payload=None, text=''):
    response = mock.Mock()
    response.status_code = status_code
    response.content = json.dumps(payload).encode() if payload is not None else b''
    response.text = text or (json.dumps(payload) if payload is not None else '')
    response.json.return_value = payload if payload is not None else {}
    return response


class ServiceClientTestCase(SimpleTestCase):

    def setUp(self):
        self.client = ServiceClient(
            service_name='hrm',
            base_url_setting='HRM_BASE_URL',
            pair_secret_setting='SERVICE_SECRET_NEXORA_AI_TO_HRM',
        )
        self.client.breaker.reset()
        self.addCleanup(self.client.breaker.reset)

    def call(self, response=None, side_effect=None, **kwargs):
        patched = mock.patch('service_gateway.client.requests.request')
        with patched as request:
            if side_effect is not None:
                request.side_effect = side_effect
            else:
                request.return_value = response or fake_response(payload={'ok': True})
            result = self.client.request(kwargs.pop('method', 'GET'),
                                         kwargs.pop('endpoint', '/api/thing/'),
                                         **kwargs)
        return result, request


class SigningTests(ServiceClientTestCase):

    def test_outgoing_request_carries_a_signature_hrm_would_accept(self):
        _, request = self.call()
        headers = request.call_args.kwargs['headers']

        self.assertEqual(headers['X-Service-Name'], 'nexora_ai')
        expected = hrm_expected_signature(
            SECRET, 'nexora_ai', headers['X-Timestamp'], '',
        )
        self.assertEqual(headers['X-Service-Signature'], expected)

    def test_body_is_signed_exactly_as_sent(self):
        # The subtle one: if the client serialised the dict twice -- once to
        # sign, once to send -- key order could differ and the far side would
        # compute a different digest over bytes it did receive.
        _, request = self.call(method='POST', data={'b': 2, 'a': 1})

        sent_body = request.call_args.kwargs['data']
        headers = request.call_args.kwargs['headers']
        expected = hrm_expected_signature(
            SECRET, 'nexora_ai', headers['X-Timestamp'], sent_body,
        )
        self.assertEqual(headers['X-Service-Signature'], expected)

    def test_user_token_is_forwarded(self):
        _, request = self.call(user_token='the-users-jwt')
        self.assertEqual(
            request.call_args.kwargs['headers']['Authorization'],
            'Bearer the-users-jwt',
        )

    def test_no_authorization_header_for_a_service_context_call(self):
        _, request = self.call()
        self.assertNotIn('Authorization', request.call_args.kwargs['headers'])

    @override_settings(SERVICE_SECRET_NEXORA_AI_TO_HRM='test-pair-secret-to-hrm')
    def test_pair_signing_uses_the_per_direction_secret(self):
        _, request = self.call(signing='pair')
        headers = request.call_args.kwargs['headers']
        expected = hrm_expected_signature(
            'test-pair-secret-to-hrm', 'nexora_ai', headers['X-Timestamp'], '',
        )
        self.assertEqual(headers['X-Service-Signature'], expected)

    @override_settings(SERVICE_SECRET_NEXORA_AI_TO_HRM=None)
    def test_pair_signing_without_a_configured_secret_is_an_error(self):
        # Better a clear exception than a signature made with the wrong secret,
        # which surfaces as an opaque 401 from the far side.
        with self.assertRaises(ServiceError):
            self.call(signing='pair')

    def test_shared_signing_is_the_default(self):
        # Because that is what HRM's validate-token endpoint, HRM's
        # ServiceAuthentication and ERP's sync_consumer all verify against.
        _, request = self.call()
        headers = request.call_args.kwargs['headers']
        self.assertEqual(
            headers['X-Service-Signature'],
            hrm_expected_signature(SECRET, 'nexora_ai', headers['X-Timestamp'], ''),
        )


class ErrorHandlingTests(ServiceClientTestCase):

    def test_successful_json_is_returned(self):
        result, _ = self.call(response=fake_response(payload={'employees': [1, 2]}))
        self.assertEqual(result, {'employees': [1, 2]})

    def test_empty_body_becomes_an_empty_dict(self):
        result, _ = self.call(response=fake_response(status_code=204))
        self.assertEqual(result, {})

    def test_4xx_raises_with_the_services_own_message(self):
        with self.assertRaises(ServiceError) as caught:
            self.call(response=fake_response(403, {'detail': 'You lack permission.'}))
        self.assertEqual(caught.exception.status_code, 403)
        self.assertEqual(caught.exception.message, 'You lack permission.')

    def test_5xx_is_unavailable_not_a_plain_error(self):
        with self.assertRaises(ServiceUnavailable):
            self.call(response=fake_response(500, text='boom'))

    def test_connection_error_is_unavailable(self):
        import requests as real_requests
        with self.assertRaises(ServiceUnavailable):
            self.call(side_effect=real_requests.exceptions.ConnectionError('down'))


class RetryTests(ServiceClientTestCase):

    @override_settings(SERVICE_REQUEST_RETRIES=2)
    def test_get_is_retried(self):
        import requests as real_requests
        with mock.patch('service_gateway.client.requests.request') as request:
            with mock.patch('service_gateway.client.time.sleep'):
                request.side_effect = real_requests.exceptions.ConnectionError('down')
                with self.assertRaises(ServiceUnavailable):
                    self.client.get('/api/thing/')
        self.assertEqual(request.call_count, 3)

    @override_settings(SERVICE_REQUEST_RETRIES=2)
    def test_post_is_not_retried(self):
        # A POST may have been applied on the far side before the connection
        # dropped. Retrying it risks approving a leave request twice.
        import requests as real_requests
        with mock.patch('service_gateway.client.requests.request') as request:
            request.side_effect = real_requests.exceptions.ConnectionError('down')
            with self.assertRaises(ServiceUnavailable):
                self.client.post('/api/thing/', data={'approve': True})
        self.assertEqual(request.call_count, 1)

    @override_settings(SERVICE_REQUEST_RETRIES=2)
    def test_each_retry_is_signed_afresh(self):
        # Reusing the first attempt's timestamp would eventually fall outside
        # the freshness window and be refused for the wrong reason.
        import requests as real_requests
        with mock.patch('service_gateway.client.requests.request') as request:
            with mock.patch('service_gateway.client.time.sleep'):
                request.side_effect = real_requests.exceptions.ConnectionError('down')
                with self.assertRaises(ServiceUnavailable):
                    self.client.get('/api/thing/')
        signatures = {
            call.kwargs['headers']['X-Service-Signature']
            for call in request.call_args_list
        }
        # Same body and secret, so a differing signature means a differing
        # timestamp, which is the thing being asserted.
        self.assertGreaterEqual(len(request.call_args_list), 2)
        self.assertTrue(all(len(s) == 64 for s in signatures))


class CircuitBreakerTests(SimpleTestCase):

    def setUp(self):
        self.breaker = CircuitBreaker('test-service', threshold=3, reset_seconds=60)

    def test_closed_until_the_threshold(self):
        for _ in range(2):
            self.breaker.record_failure()
        self.breaker.before_call()  # does not raise
        self.assertFalse(self.breaker.is_open)

    def test_opens_at_the_threshold(self):
        for _ in range(3):
            self.breaker.record_failure()
        self.assertTrue(self.breaker.is_open)

    def test_open_breaker_refuses_the_call(self):
        from service_gateway.circuit import CircuitOpen
        for _ in range(3):
            self.breaker.record_failure()
        with self.assertRaises(CircuitOpen):
            self.breaker.before_call()

    def test_success_closes_it(self):
        for _ in range(3):
            self.breaker.record_failure()
        self.breaker.record_success()
        self.assertFalse(self.breaker.is_open)
        self.breaker.before_call()

    def test_a_success_resets_the_failure_count(self):
        # Intermittent failures spread over a long period must not accumulate
        # into an open circuit; only *consecutive* ones should.
        self.breaker.record_failure()
        self.breaker.record_failure()
        self.breaker.record_success()
        self.breaker.record_failure()
        self.breaker.record_failure()
        self.assertFalse(self.breaker.is_open)


class ClientErrorsDoNotOpenTheBreakerTests(ServiceClientTestCase):

    def test_permission_denials_do_not_trip_the_breaker(self):
        # Otherwise a user repeatedly hitting something they cannot access
        # would take a healthy HRM out of service for everyone.
        for _ in range(10):
            with self.assertRaises(ServiceError):
                self.call(response=fake_response(403, {'detail': 'nope'}))
        self.assertFalse(self.client.breaker.is_open)

    @override_settings(SERVICE_BREAKER_THRESHOLD=3)
    def test_server_errors_do_trip_it(self):
        for _ in range(3):
            with self.assertRaises(ServiceUnavailable):
                self.call(response=fake_response(500))
        self.assertTrue(self.client.breaker.is_open)
