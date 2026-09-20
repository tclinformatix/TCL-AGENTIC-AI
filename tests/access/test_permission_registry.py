"""The registry HRM reads to learn what this service gates on.

If this endpoint stops answering, or answers something HRM cannot parse, the
`nexora-ai` feature stops being reconciled. Nothing breaks immediately -- the
existing Feature row keeps working -- which is exactly why it is worth a test:
the failure would surface much later, as a feature nobody can grant.
"""
import json
import time

from django.test import TestCase
from django.urls import reverse

from authentication.permissions import NEXORA_AI_ACTION, NEXORA_AI_FEATURE
from tests.service_auth.reference import hrm_expected_signature

SECRET = 'test-shared-mesh-secret'


class PermissionRegistryTests(TestCase):

    def setUp(self):
        self.url = reverse('permission_manager:permission-registry')

    def signed_post(self, service='hrm', secret=SECRET):
        body = json.dumps({})
        timestamp = str(int(time.time()))
        return self.client.post(
            self.url, data=body, content_type='application/json',
            HTTP_X_SERVICE_NAME=service,
            HTTP_X_TIMESTAMP=timestamp,
            HTTP_X_SERVICE_SIGNATURE=hrm_expected_signature(
                secret, service, timestamp, body),
        )

    def test_hrm_gets_the_feature_it_needs_to_create(self):
        response = self.signed_post()
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload['service'], 'nexora_ai')
        self.assertIn(NEXORA_AI_FEATURE, payload['features'])
        self.assertIn(NEXORA_AI_ACTION,
                      payload['features'][NEXORA_AI_FEATURE]['actions'])

    def test_the_payload_is_the_shape_hrm_parses(self):
        """HRM's `snapshot_from_payload` reads exactly these keys."""
        payload = self.signed_post().json()
        self.assertIsInstance(payload.get('features'), dict)
        for spec in payload['features'].values():
            self.assertIsInstance(spec.get('actions'), list)
            self.assertIsInstance(spec.get('label'), str)

    def test_an_unsigned_request_is_refused(self):
        """It is mesh-only: a person's token must not reach it."""
        self.assertEqual(self.client.post(self.url).status_code, 401)

    def test_a_wrongly_signed_request_is_refused(self):
        self.assertEqual(self.signed_post(secret='not-the-secret').status_code, 401)

    def test_an_unlisted_service_is_refused(self):
        self.assertEqual(self.signed_post(service='nobody').status_code, 401)
