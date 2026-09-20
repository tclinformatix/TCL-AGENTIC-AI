"""The `nexora-ai` feature gate.

The gate is what actually decides who may use the assistant. Hiding the button
in the frontend is a courtesy; these tests are about the part that holds when
someone types the URL instead.

Two properties are worth stating separately, because they fail in opposite
directions:

* a user HRM has not granted the feature is refused -- 403, on every endpoint;
* HRM being *unreachable* is not a refusal -- 503, because answering 403 would
  tell people they had lost access they still hold, and would make the
  frontend hide the feature from everyone during an HRM blip.
"""
import json
from unittest import mock

from django.test import AsyncClient, TestCase, TransactionTestCase
from django.urls import reverse

from authentication.models import NexoraUser
from authentication.permission_client import HRMPermissionClient, PermissionCheckError
from authentication.permissions import (
    NEXORA_AI_ACTION,
    NEXORA_AI_FEATURE,
    HasNexoraAIAccess,
    PermissionServiceUnavailable,
    user_has_ai_access,
)
from conversations.models import Conversation

USER_ID = '11111111-1111-4111-8111-111111111111'
USER_DATA = {
    'valid': True,
    'user_id': USER_ID,
    'username': 'asha',
    'employee_id': 'TCL10001',
    'company_reference_id': 4,
    'permissions': [],
    'groups': [],
}


class GatedEndpointTests(TestCase):
    """Every user-facing endpoint refuses a user without the feature."""

    def setUp(self):
        for target in ('authentication.middleware.HRMAuthClient.validate_token',
                       'authentication.drf_auth.HRMAuthClient.validate_token'):
            patcher = mock.patch(target)
            patcher.start().return_value = dict(USER_DATA)
            self.addCleanup(patcher.stop)

        self.has_feature = mock.patch.object(HRMPermissionClient, 'has_feature').start()
        self.addCleanup(mock.patch.stopall)
        self.auth = {'HTTP_AUTHORIZATION': 'Bearer test-token'}

    def urls(self):
        conversation = Conversation.objects.create(user_id=USER_ID)
        return [
            ('get', reverse('conversations:conversation-list'), {}),
            ('post', reverse('conversations:conversation-list'), {}),
            ('get', reverse('conversations:conversation-detail', args=[conversation.id]), {}),
            ('post', reverse('conversations:message-create', args=[conversation.id]),
             {'content': 'hi'}),
            ('post', reverse('conversations:attachment-upload'), {}),
        ]

    def test_without_the_feature_every_endpoint_is_forbidden(self):
        self.has_feature.return_value = False
        for method, url, payload in self.urls():
            with self.subTest(url=url, method=method):
                response = getattr(self.client, method)(url, payload, **self.auth)
                self.assertEqual(response.status_code, 403)

    def test_with_the_feature_the_same_endpoints_are_reachable(self):
        """The mirror image, so a 403 above cannot be some unrelated failure."""
        self.has_feature.return_value = True
        for method, url, payload in self.urls():
            with self.subTest(url=url, method=method):
                response = getattr(self.client, method)(url, payload, **self.auth)
                self.assertNotEqual(response.status_code, 403)

    def test_the_gate_asks_about_the_right_feature(self):
        self.has_feature.return_value = True
        self.client.get(reverse('conversations:conversation-list'), **self.auth)
        _user, feature = self.has_feature.call_args[0][:2]
        self.assertEqual(feature, NEXORA_AI_FEATURE)
        self.assertEqual(
            self.has_feature.call_args[0][2]
            if len(self.has_feature.call_args[0]) > 2
            else self.has_feature.call_args[1].get('action', NEXORA_AI_ACTION),
            NEXORA_AI_ACTION,
        )

    def test_hrm_unreachable_is_503_not_403(self):
        """"We cannot ask" must never be delivered as "you are not allowed"."""
        self.has_feature.side_effect = PermissionCheckError('HRM down')
        response = self.client.get(reverse('conversations:conversation-list'), **self.auth)
        self.assertEqual(response.status_code, 503)


class StreamingGateTests(TransactionTestCase):
    """The SSE endpoint has no DRF permission classes, so it is gated by hand.

    That hand-written check is the one most likely to be forgotten, which is
    exactly why it is tested separately from the DRF endpoints.
    """

    def setUp(self):
        patcher = mock.patch('authentication.middleware.HRMAuthClient.validate_token')
        patcher.start().return_value = dict(USER_DATA)
        self.addCleanup(mock.patch.stopall)

        self.has_feature = mock.patch.object(HRMPermissionClient, 'has_feature').start()
        self.conversation = Conversation.objects.create(user_id=USER_ID)
        self.url = reverse('conversations:conversation-stream', args=[self.conversation.id])

    async def post(self):
        return await AsyncClient().post(
            self.url,
            data=json.dumps({'content': 'hello'}),
            content_type='application/json',
            # `headers=`, not `HTTP_AUTHORIZATION=`: the ASGI client builds its
            # scope from this dict, and the WSGI-style kwarg never arrives.
            headers={'authorization': 'Bearer test-token'},
        )

    async def test_without_the_feature_the_stream_is_forbidden(self):
        self.has_feature.return_value = False
        response = await self.post()
        self.assertEqual(response.status_code, 403)

    async def test_hrm_unreachable_is_503_not_403(self):
        self.has_feature.side_effect = PermissionCheckError('HRM down')
        response = await self.post()
        self.assertEqual(response.status_code, 503)


class UserHasAIAccessTests(TestCase):
    """The shared helper both gates call."""

    def setUp(self):
        self.has_feature = mock.patch.object(HRMPermissionClient, 'has_feature').start()
        self.addCleanup(mock.patch.stopall)

    def user(self, **overrides):
        return NexoraUser({**USER_DATA, **overrides})

    def test_a_blocked_user_is_refused_without_asking_hrm(self):
        """Blocked is decided here; there is no point asking about a feature."""
        self.assertFalse(user_has_ai_access(self.user(is_blocked=True)))
        self.has_feature.assert_not_called()

    def test_an_inactive_user_is_refused_without_asking_hrm(self):
        self.assertFalse(user_has_ai_access(self.user(is_active=False)))
        self.has_feature.assert_not_called()

    def test_a_service_identity_is_not_a_person(self):
        from authentication.models import ServiceIdentity
        self.assertFalse(user_has_ai_access(ServiceIdentity('hrm')))

    def test_none_is_refused(self):
        self.assertFalse(user_has_ai_access(None))

    def test_permission_check_error_becomes_a_503_exception(self):
        self.has_feature.side_effect = PermissionCheckError('HRM down')
        with self.assertRaises(PermissionServiceUnavailable) as caught:
            user_has_ai_access(self.user())
        self.assertEqual(caught.exception.status_code, 503)

    def test_the_permission_class_uses_the_same_helper(self):
        self.has_feature.return_value = False
        request = mock.Mock(user=self.user())
        self.assertFalse(HasNexoraAIAccess().has_permission(request, None))
