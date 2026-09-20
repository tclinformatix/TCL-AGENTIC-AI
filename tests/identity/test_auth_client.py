"""Validating a person's token with HRM.

The most-travelled code path in the service: every authenticated request goes
through it. The tests here are mostly about the cache, because the cache is
where a mistake becomes a security problem rather than a performance one.
"""
import base64
import json
import time
from unittest import mock

from django.core.cache import cache
from django.test import SimpleTestCase, override_settings

from authentication.client import (
    AuthenticationError,
    HRMAuthClient,
    _local_auth_cache,
    _seconds_until_expiry,
)

VALID_USER = {
    'valid': True,
    'user_id': 42,
    'username': 'someone',
    'email': 'someone@example.com',
    'company_reference_id': 7,
    'permissions': ['view_employee'],
    'groups': ['staff'],
}


def jwt_expiring_in(seconds):
    """A structurally valid JWT with an ``exp``. The signature is not checked."""
    payload = base64.urlsafe_b64encode(
        json.dumps({'exp': int(time.time()) + seconds, 'user_id': 42}).encode()
    ).decode().rstrip('=')
    return f'header.{payload}.signature'


def http_response(status_code=200, payload=None):
    response = mock.Mock()
    response.status_code = status_code
    response.json.return_value = payload if payload is not None else {}
    response.text = json.dumps(payload) if payload is not None else ''
    return response


class AuthClientTestCase(SimpleTestCase):

    def setUp(self):
        cache.clear()
        _local_auth_cache.clear()
        self.addCleanup(cache.clear)
        self.addCleanup(_local_auth_cache.clear)

    def validate(self, token='a.b.c', response=None, side_effect=None):
        patched = mock.patch('authentication.client.get_session')
        with patched as get_session:
            session = get_session.return_value
            if side_effect is not None:
                session.post.side_effect = side_effect
            else:
                session.post.return_value = response or http_response(payload=VALID_USER)
            result = HRMAuthClient.validate_token(token)
        return result, session


class SuccessTests(AuthClientTestCase):

    def test_returns_hrms_description_of_the_user(self):
        result, _ = self.validate()
        self.assertEqual(result['user_id'], 42)
        self.assertEqual(result['username'], 'someone')

    def test_request_is_mesh_signed(self):
        _, session = self.validate()
        headers = session.post.call_args.kwargs['headers']
        self.assertEqual(headers['X-Service-Name'], 'nexora_ai')
        self.assertIn('X-Service-Signature', headers)
        self.assertIn('X-Timestamp', headers)

    def test_body_sent_is_the_body_signed(self):
        from tests.service_auth.reference import hrm_expected_signature
        _, session = self.validate(token='tok')
        kwargs = session.post.call_args.kwargs
        expected = hrm_expected_signature(
            'test-shared-mesh-secret', 'nexora_ai',
            kwargs['headers']['X-Timestamp'], kwargs['data'],
        )
        self.assertEqual(kwargs['headers']['X-Service-Signature'], expected)
        self.assertEqual(json.loads(kwargs['data']), {'token': 'tok'})


class CachingTests(AuthClientTestCase):

    def test_second_validation_does_not_call_hrm(self):
        self.validate(token='cache-me')
        _, session = self.validate(token='cache-me')
        session.post.assert_not_called()

    def test_different_tokens_are_cached_separately(self):
        self.validate(token='token-one')
        _, session = self.validate(token='token-two')
        session.post.assert_called_once()

    def test_cache_key_does_not_contain_the_token(self):
        # The token is a bearer credential; putting it in a Redis key name puts
        # it in every key listing and every slow-log line.
        key = HRMAuthClient.cache_key('super-secret-token')
        self.assertNotIn('super-secret-token', key)
        self.assertTrue(key.startswith('nexora_ai_auth:'))

    def test_a_validation_is_never_cached_past_the_tokens_expiry(self):
        # The property that stops a cache from extending a session's lifetime.
        token = jwt_expiring_in(10)
        ttl = HRMAuthClient._cache_ttl_for(token, 300)
        self.assertLessEqual(ttl, 10)

    def test_long_lived_token_uses_the_configured_ttl(self):
        token = jwt_expiring_in(86400)
        self.assertEqual(HRMAuthClient._cache_ttl_for(token, 300), 300)

    def test_an_expired_token_is_not_cached_at_all(self):
        token = jwt_expiring_in(-100)
        self.assertLessEqual(HRMAuthClient._cache_ttl_for(token, 300), 0)

    def test_unreadable_expiry_falls_back_to_the_configured_ttl(self):
        self.assertIsNone(_seconds_until_expiry('not-a-jwt'))
        self.assertEqual(HRMAuthClient._cache_ttl_for('not-a-jwt', 300), 300)

    def test_forget_drops_a_cached_validation(self):
        self.validate(token='forget-me')
        HRMAuthClient.forget('forget-me')
        _, session = self.validate(token='forget-me')
        session.post.assert_called_once()


class FailureTests(AuthClientTestCase):

    def test_hrm_401_becomes_a_401(self):
        with self.assertRaises(AuthenticationError) as caught:
            self.validate(response=http_response(401, {'error': 'Token expired'}))
        self.assertEqual(caught.exception.status_code, 401)
        self.assertEqual(caught.exception.message, 'Token expired')

    def test_valid_false_in_a_200_is_also_a_401(self):
        # HRM answers a rejected token both ways depending on where in its view
        # the rejection happened. Treating the 200 form as success is how a
        # service ends up trusting a dict with no user in it.
        with self.assertRaises(AuthenticationError) as caught:
            self.validate(response=http_response(200, {'valid': False, 'error': 'nope'}))
        self.assertEqual(caught.exception.status_code, 401)

    def test_a_200_missing_required_fields_is_not_trusted(self):
        with self.assertRaises(AuthenticationError) as caught:
            self.validate(response=http_response(200, {'valid': True}))
        self.assertEqual(caught.exception.status_code, 503)

    def test_hrm_500_is_503_not_401(self):
        # The distinction reaches the browser: a 401 logs the user out, a 503
        # tells them to try again. Getting this wrong logs people out whenever
        # HRM has a slow minute.
        with self.assertRaises(AuthenticationError) as caught:
            self.validate(response=http_response(500))
        self.assertEqual(caught.exception.status_code, 503)

    def test_timeout_is_503(self):
        import requests
        with self.assertRaises(AuthenticationError) as caught:
            self.validate(side_effect=requests.exceptions.Timeout())
        self.assertEqual(caught.exception.status_code, 503)

    def test_connection_error_is_503(self):
        import requests
        with self.assertRaises(AuthenticationError) as caught:
            self.validate(side_effect=requests.exceptions.ConnectionError())
        self.assertEqual(caught.exception.status_code, 503)

    def test_failures_are_not_cached(self):
        import requests
        with self.assertRaises(AuthenticationError):
            self.validate(token='flaky', side_effect=requests.exceptions.ConnectionError())
        # A transient HRM outage must not lock a valid token out for the whole
        # cache TTL.
        result, _ = self.validate(token='flaky')
        self.assertEqual(result['user_id'], 42)

    def test_empty_token_is_rejected_before_any_network_call(self):
        with self.assertRaises(ValueError):
            HRMAuthClient.validate_token('')

    @override_settings(HRM_AUTH_URL='')
    def test_unconfigured_auth_url_is_503(self):
        with self.assertRaises(AuthenticationError) as caught:
            HRMAuthClient.validate_token('a.b.c')
        self.assertEqual(caught.exception.status_code, 503)
