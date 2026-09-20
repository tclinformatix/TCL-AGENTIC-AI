"""Middleware, the DRF class, and the user object.

These cover the path a browser request takes: header -> middleware ->
NexoraUser -> permission class.
"""
from unittest import mock

from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache
from django.test import RequestFactory, TestCase
from django.urls import reverse

from authentication.client import AuthenticationError, _local_auth_cache
from authentication.middleware import HRMAuthenticationMiddleware
from authentication.models import NexoraUser, ServiceIdentity
from authentication.permissions import IsNexoraUser

USER_ID = '77777777-7777-4777-8777-777777777777'

USER_DATA = {
    'valid': True,
    'user_id': USER_ID,
    'username': 'rifat',
    'email': 'rifat@example.com',
    'company_reference_id': 3,
    'permissions': ['view_employee', 'analytics.view'],
    'groups': ['hr'],
}


class NexoraUserTests(TestCase):

    def test_carries_what_hrm_said(self):
        user = NexoraUser(USER_DATA)
        self.assertEqual(str(user.id), USER_ID)
        self.assertEqual(user.pk, user.id)
        self.assertEqual(user.username, 'rifat')
        self.assertEqual(user.company_reference_id, 3)
        self.assertTrue(user.is_authenticated)
        self.assertFalse(user.is_anonymous)

    def test_the_uuid_id_is_coerced_so_comparisons_hold(self):
        # UUID('x') == 'x' is False. Without coercion an ownership check would
        # refuse the owner their own conversation, and an ORM filter on the
        # raw string would raise rather than return nothing.
        import uuid
        user = NexoraUser(USER_DATA)
        self.assertIsInstance(user.id, uuid.UUID)
        self.assertEqual(user.id, uuid.UUID(USER_ID))

    def test_a_non_uuid_id_is_left_alone(self):
        # So a deployment whose HRM uses integer ids still works.
        user = NexoraUser({**USER_DATA, 'user_id': 42})
        self.assertEqual(user.id, 42)

    def test_requires_an_id_and_a_username(self):
        with self.assertRaises(ValueError):
            NexoraUser({'username': 'x'})
        with self.assertRaises(ValueError):
            NexoraUser({'user_id': 1})

    def test_rejects_a_non_dict(self):
        with self.assertRaises(TypeError):
            NexoraUser(['not', 'a', 'dict'])

    def test_permission_checks_read_hrms_list(self):
        user = NexoraUser(USER_DATA)
        self.assertTrue(user.has_perm('view_employee'))
        self.assertFalse(user.has_perm('delete_everything'))
        self.assertTrue(user.has_perms(['view_employee', 'analytics.view']))
        self.assertFalse(user.has_perms(['view_employee', 'nope']))

    def test_superuser_has_everything(self):
        user = NexoraUser({**USER_DATA, 'is_superuser': True})
        self.assertTrue(user.has_perm('anything_at_all'))

    def test_group_membership(self):
        user = NexoraUser(USER_DATA)
        self.assertTrue(user.in_group('hr'))
        self.assertFalse(user.in_group('finance'))

    def test_malformed_permissions_become_an_empty_list(self):
        # Fail closed: a permissions field that is not a list grants nothing
        # rather than raising in the middle of authentication.
        user = NexoraUser({**USER_DATA, 'permissions': 'view_employee'})
        self.assertEqual(user.permissions, [])
        self.assertFalse(user.has_perm('view_employee'))


class ServiceIdentityTests(TestCase):

    def test_a_service_holds_no_user_permissions(self):
        # Anything gated on a person's rights must be called with that person's
        # token, never as the service.
        service = ServiceIdentity('hrm')
        self.assertTrue(service.is_authenticated)
        self.assertFalse(service.has_perm('view_employee'))
        self.assertFalse(service.has_perms(['anything']))
        self.assertFalse(service.is_superuser)


class MiddlewareTests(TestCase):

    def setUp(self):
        cache.clear()
        _local_auth_cache.clear()
        self.addCleanup(cache.clear)
        self.addCleanup(_local_auth_cache.clear)
        self.factory = RequestFactory()
        self.middleware = HRMAuthenticationMiddleware(lambda request: None)

    def process(self, request, validate=None):
        patched = mock.patch('authentication.middleware.HRMAuthClient.validate_token')
        with patched as mocked:
            if validate is not None:
                if isinstance(validate, Exception):
                    mocked.side_effect = validate
                else:
                    mocked.return_value = validate
            self.middleware.process_request(request)
        return request

    def test_valid_token_produces_a_nexora_user(self):
        request = self.factory.get('/api/nexora-ai/conversations/',
                                   HTTP_AUTHORIZATION='Bearer good-token')
        self.process(request, validate=dict(USER_DATA))
        self.assertIsInstance(request.user, NexoraUser)
        self.assertEqual(str(request.user.id), USER_ID)
        self.assertEqual(request.auth_method, 'hrm_jwt')

    def test_the_token_is_kept_on_the_user_for_forwarding(self):
        # This is what lets a tool call reach HRM as the person.
        request = self.factory.get('/api/nexora-ai/conversations/',
                                   HTTP_AUTHORIZATION='Bearer good-token')
        self.process(request, validate=dict(USER_DATA))
        self.assertEqual(request.user.token, 'good-token')

    def test_no_header_is_anonymous_not_an_error(self):
        request = self.factory.get('/api/nexora-ai/conversations/')
        self.process(request)
        self.assertIsInstance(request.user, AnonymousUser)

    def test_malformed_header_is_anonymous(self):
        for header in ('Bearer', 'Basic abc', 'just-a-token', 'Bearer a b'):
            request = self.factory.get('/x/', HTTP_AUTHORIZATION=header)
            self.process(request)
            self.assertIsInstance(request.user, AnonymousUser, header)

    def test_failed_validation_is_anonymous_with_the_reason_recorded(self):
        request = self.factory.get('/api/nexora-ai/conversations/',
                                   HTTP_AUTHORIZATION='Bearer bad')
        self.process(request, validate=AuthenticationError('Token expired', 401))
        self.assertIsInstance(request.user, AnonymousUser)
        self.assertEqual(request.auth_error.status_code, 401)

    def test_hrm_being_down_does_not_500_the_request(self):
        request = self.factory.get('/api/nexora-ai/conversations/',
                                   HTTP_AUTHORIZATION='Bearer good')
        self.process(request, validate=AuthenticationError('unavailable', 503))
        self.assertIsInstance(request.user, AnonymousUser)
        self.assertEqual(request.auth_error.status_code, 503)

    def test_health_endpoints_skip_validation_entirely(self):
        # A liveness probe must not cost a call to HRM every few seconds.
        request = self.factory.get('/health/')
        with mock.patch('authentication.middleware.HRMAuthClient.validate_token') as mocked:
            self.middleware.process_request(request)
            mocked.assert_not_called()


class PermissionTests(TestCase):

    def setUp(self):
        self.factory = RequestFactory()
        self.permission = IsNexoraUser()

    def as_user(self, **overrides):
        request = self.factory.get('/x/')
        request.user = NexoraUser({**USER_DATA, **overrides})
        return request

    def test_a_normal_user_is_allowed(self):
        self.assertTrue(self.permission.has_permission(self.as_user(), None))

    def test_a_blocked_user_is_refused(self):
        # HRM keeps a blocked user's row active and their token still
        # validates, so every consumer has to enforce this separately.
        self.assertFalse(
            self.permission.has_permission(self.as_user(is_blocked=True), None)
        )

    def test_an_inactive_user_is_refused(self):
        self.assertFalse(
            self.permission.has_permission(self.as_user(is_active=False), None)
        )

    def test_anonymous_is_refused(self):
        request = self.factory.get('/x/')
        request.user = AnonymousUser()
        self.assertFalse(self.permission.has_permission(request, None))

    def test_a_service_is_not_a_user(self):
        request = self.factory.get('/x/')
        request.user = ServiceIdentity('hrm')
        self.assertFalse(self.permission.has_permission(request, None))


class EndpointAuthTests(TestCase):

    def test_conversations_require_authentication(self):
        response = self.client.get(reverse('conversations:conversation-list'))
        self.assertIn(response.status_code, (401, 403))
