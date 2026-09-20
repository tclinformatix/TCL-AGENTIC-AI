"""The signature itself.

If these fail, Nexora AI cannot talk to HRM or ERP at all -- and the failure it
would produce in production is an unexplained 401 on a user's first message,
which is close to the worst possible way to discover it.
"""
import hashlib
import hmac
import time

from django.test import SimpleTestCase

from authentication import signing

from .reference import erp_expected_signature, hrm_expected_signature

SECRET = 'test-shared-mesh-secret'


class MessageFormatTests(SimpleTestCase):

    def test_message_is_name_timestamp_body_joined_by_colons(self):
        # The exact string HRM and ERP build. Asserted literally so that a
        # change to the format cannot pass unnoticed.
        self.assertEqual(
            signing.build_message('nexora_ai', '1700000000', '{"a":1}'),
            'nexora_ai:1700000000:{"a":1}',
        )

    def test_empty_body_is_a_trailing_colon_not_an_omission(self):
        # A GET has no body. Dropping the separator instead of signing an empty
        # string would produce a different digest than the far side computes.
        self.assertEqual(
            signing.build_message('nexora_ai', '1700000000', ''),
            'nexora_ai:1700000000:',
        )


class InteroperabilityTests(SimpleTestCase):
    """Our signature must equal the one HRM and ERP independently compute."""

    def test_matches_hrms_verifier(self):
        ours = signing.sign(SECRET, 'nexora_ai', '1700000000', '{"token":"abc"}')
        theirs = hrm_expected_signature(SECRET, 'nexora_ai', '1700000000', '{"token":"abc"}')
        self.assertEqual(ours, theirs)

    def test_matches_erps_verifier(self):
        ours = signing.sign(SECRET, 'nexora_ai', '1700000000', '{"x":1}')
        theirs = erp_expected_signature(SECRET, 'nexora_ai', '1700000000', '{"x":1}')
        self.assertEqual(ours, theirs)

    def test_we_accept_what_hrm_would_send_us(self):
        # The reverse direction: HRM signing a call into this service.
        timestamp = signing.timestamp_now()
        body = '{"event_type":"ping"}'
        theirs = hrm_expected_signature(SECRET, 'hrm', timestamp, body)
        self.assertTrue(signing.verify(SECRET, 'hrm', timestamp, body, theirs))

    def test_golden_vector(self):
        # A frozen input/output pair. Catches a change to the hash, the
        # encoding, or the digest format that the other tests would miss
        # because they recompute both sides the same new way.
        expected = hmac.new(
            b'test-shared-mesh-secret',
            b'nexora_ai:1700000000:{"token":"abc"}',
            hashlib.sha256,
        ).hexdigest()
        self.assertEqual(
            signing.sign(SECRET, 'nexora_ai', '1700000000', '{"token":"abc"}'),
            expected,
        )


class VerificationTests(SimpleTestCase):

    def test_accepts_its_own_signature(self):
        signature = signing.sign(SECRET, 'nexora_ai', '1700000000', 'body')
        self.assertTrue(signing.verify(SECRET, 'nexora_ai', '1700000000', 'body', signature))

    def test_rejects_a_changed_body(self):
        # The whole reason the body is inside the signature.
        signature = signing.sign(SECRET, 'nexora_ai', '1700000000', '{"amount":10}')
        self.assertFalse(
            signing.verify(SECRET, 'nexora_ai', '1700000000', '{"amount":1000}', signature)
        )

    def test_rejects_a_changed_timestamp(self):
        signature = signing.sign(SECRET, 'nexora_ai', '1700000000', 'body')
        self.assertFalse(
            signing.verify(SECRET, 'nexora_ai', '1700000001', 'body', signature)
        )

    def test_rejects_a_changed_service_name(self):
        signature = signing.sign(SECRET, 'nexora_ai', '1700000000', 'body')
        self.assertFalse(signing.verify(SECRET, 'hrm', '1700000000', 'body', signature))

    def test_rejects_a_different_secret(self):
        signature = signing.sign(SECRET, 'nexora_ai', '1700000000', 'body')
        self.assertFalse(
            signing.verify('a-different-secret', 'nexora_ai', '1700000000', 'body', signature)
        )

    def test_rejects_an_empty_signature(self):
        self.assertFalse(signing.verify(SECRET, 'nexora_ai', '1700000000', 'body', ''))
        self.assertFalse(signing.verify(SECRET, 'nexora_ai', '1700000000', 'body', None))

    def test_refuses_to_sign_without_a_secret(self):
        # An unset secret must be loud. Signing with '' would produce a valid
        # digest of the wrong thing and fail far away from the cause.
        with self.assertRaises(ValueError):
            signing.sign('', 'nexora_ai', '1700000000', 'body')

    def test_verification_with_no_secret_fails_closed(self):
        self.assertFalse(signing.verify('', 'nexora_ai', '1700000000', 'body', 'abc'))


class TimestampTests(SimpleTestCase):

    def test_now_is_fresh(self):
        self.assertTrue(signing.timestamp_is_fresh(signing.timestamp_now()))

    def test_old_timestamp_is_stale(self):
        old = str(int(time.time()) - 600)
        self.assertFalse(signing.timestamp_is_fresh(old, tolerance=300))

    def test_future_timestamp_is_also_stale(self):
        # Absolute difference, not elapsed time. Accepting the future would
        # hand an attacker a signature valid arbitrarily far ahead.
        future = str(int(time.time()) + 600)
        self.assertFalse(signing.timestamp_is_fresh(future, tolerance=300))

    def test_within_tolerance_is_fresh(self):
        recent = str(int(time.time()) - 60)
        self.assertTrue(signing.timestamp_is_fresh(recent, tolerance=300))

    def test_garbage_timestamp_is_not_fresh(self):
        for value in ('', 'not-a-number', None, '2024-01-01'):
            self.assertFalse(signing.timestamp_is_fresh(value))

    def test_float_timestamp_is_accepted(self):
        # ERP's auth client sends str(time.time()), a float. HRM parses with
        # float(), so both forms are valid on the wire and we must accept both.
        self.assertTrue(signing.timestamp_is_fresh(str(time.time())))


class SignedHeaderTests(SimpleTestCase):

    def test_headers_carry_the_three_mesh_fields(self):
        headers = signing.signed_headers(SECRET, 'nexora_ai', '{}')
        self.assertEqual(headers['X-Service-Name'], 'nexora_ai')
        self.assertIn('X-Timestamp', headers)
        self.assertIn('X-Service-Signature', headers)

    def test_signature_in_headers_verifies(self):
        headers = signing.signed_headers(SECRET, 'nexora_ai', '{"a":1}')
        self.assertTrue(signing.verify(
            SECRET, 'nexora_ai', headers['X-Timestamp'], '{"a":1}',
            headers['X-Service-Signature'],
        ))

    def test_user_token_is_forwarded_as_a_bearer_header(self):
        # The property that keeps this service from being a privilege
        # escalation: downstream sees the person, not just the service.
        headers = signing.signed_headers(SECRET, 'nexora_ai', '', user_token='jwt-here')
        self.assertEqual(headers['Authorization'], 'Bearer jwt-here')

    def test_no_authorization_header_without_a_user_token(self):
        headers = signing.signed_headers(SECRET, 'nexora_ai', '')
        self.assertNotIn('Authorization', headers)

    def test_user_token_is_not_part_of_the_signature(self):
        # It must not be: HRM verifies the signature over the body alone, and
        # including the token would make every signature fail there.
        with_token = signing.signed_headers(SECRET, 'nexora_ai', 'body', user_token='jwt')
        self.assertTrue(signing.verify(
            SECRET, 'nexora_ai', with_token['X-Timestamp'], 'body',
            with_token['X-Service-Signature'],
        ))
