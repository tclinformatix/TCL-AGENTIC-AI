"""Asking HRM whether someone holds a feature.

The interesting cases are all about refusing to guess. A permission client
that turns an unreadable answer into False is worse than one that fails: the
False gets cached, and the user is locked out of something they hold until the
entry expires.
"""
import json
from unittest import mock

from django.core.cache import cache
from django.test import SimpleTestCase, override_settings

from authentication.models import NexoraUser
from authentication.permission_client import (
    GRACE_PREFIX,
    HRMPermissionClient,
    PermissionCheckError,
)

USER_DATA = {
    'valid': True,
    'user_id': '11111111-1111-4111-8111-111111111111',
    'username': 'asha',
    'employee_id': 'TCL10001',
    'company_reference_id': 4,
}


def response(status=200, payload=None, text=''):
    reply = mock.Mock()
    reply.status_code = status
    reply.text = text or json.dumps(payload or {})
    reply.json.return_value = payload if payload is not None else {}
    return reply


@override_settings(HRM_BASE_URL='http://hrm.invalid', PERMISSION_CACHE_TTL=300)
class HRMPermissionClientTests(SimpleTestCase):

    def setUp(self):
        cache.clear()
        # The per-process cache is module state and outlives a test.
        from authentication import permission_client
        permission_client._local_permission_cache.clear()

        self.session = mock.patch(
            'authentication.permission_client.get_session'
        ).start()
        self.post = self.session.return_value.post
        self.addCleanup(mock.patch.stopall)
        self.addCleanup(cache.clear)

        self.user = NexoraUser(dict(USER_DATA))

    # -- what HRM says ----------------------------------------------------

    def test_a_granted_feature_is_true(self):
        self.post.return_value = response(200, {'has_permission': True})
        self.assertTrue(HRMPermissionClient.has_feature(self.user, 'nexora-ai'))

    def test_a_withheld_feature_is_false(self):
        self.post.return_value = response(200, {'has_permission': False})
        self.assertFalse(HRMPermissionClient.has_feature(self.user, 'nexora-ai'))

    def test_an_unknown_user_is_a_definite_no(self):
        """404 is the one non-200 that is an answer rather than an outage."""
        self.post.return_value = response(404, {'error': 'User not found'})
        self.assertFalse(HRMPermissionClient.has_feature(self.user, 'nexora-ai'))

    def test_a_reply_without_the_field_is_refused_not_read_as_false(self):
        self.post.return_value = response(200, {'user': 'asha'})
        with self.assertRaises(PermissionCheckError):
            HRMPermissionClient.has_feature(self.user, 'nexora-ai')

    def test_a_500_is_refused_not_read_as_false(self):
        self.post.return_value = response(500, text='boom')
        with self.assertRaises(PermissionCheckError):
            HRMPermissionClient.has_feature(self.user, 'nexora-ai')

    # -- who is asked about -----------------------------------------------

    def test_hrm_is_asked_by_username_not_by_uuid(self):
        """HRM resolves username/employee id; its pk lookup is int-only, so a
        UUID would silently resolve to nobody and deny."""
        self.post.return_value = response(200, {'has_permission': True})
        HRMPermissionClient.has_feature(self.user, 'nexora-ai')
        sent = json.loads(self.post.call_args.kwargs['data'])
        self.assertEqual(sent['user_id'], 'asha')
        self.assertEqual(sent['feature_name'], 'nexora-ai')
        self.assertEqual(sent['action_name'], 'view')
        self.assertEqual(sent['company_id'], 4)

    def test_a_user_with_no_identifier_is_denied_without_asking(self):
        user = NexoraUser({**USER_DATA, 'username': '', 'employee_id': ''})
        self.assertFalse(HRMPermissionClient.has_feature(user, 'nexora-ai'))
        self.post.assert_not_called()

    def test_a_superuser_is_not_asked_about(self):
        """HRM answers True for superusers anyway; skipping saves a call."""
        user = NexoraUser({**USER_DATA, 'is_superuser': True})
        self.assertTrue(HRMPermissionClient.has_feature(user, 'nexora-ai'))
        self.post.assert_not_called()

    # -- caching ----------------------------------------------------------

    def test_a_second_ask_is_served_from_cache(self):
        self.post.return_value = response(200, {'has_permission': True})
        HRMPermissionClient.has_feature(self.user, 'nexora-ai')
        HRMPermissionClient.has_feature(self.user, 'nexora-ai')
        self.assertEqual(self.post.call_count, 1)

    def test_a_denial_is_cached_too(self):
        """Otherwise every refused request becomes a round trip to HRM."""
        self.post.return_value = response(200, {'has_permission': False})
        HRMPermissionClient.has_feature(self.user, 'nexora-ai')
        HRMPermissionClient.has_feature(self.user, 'nexora-ai')
        self.assertEqual(self.post.call_count, 1)

    def test_different_features_are_cached_separately(self):
        self.post.return_value = response(200, {'has_permission': True})
        HRMPermissionClient.has_feature(self.user, 'nexora-ai')
        HRMPermissionClient.has_feature(self.user, 'something-else')
        self.assertEqual(self.post.call_count, 2)

    # -- HRM unreachable ---------------------------------------------------

    def test_the_last_answer_is_reused_while_hrm_is_down(self):
        self.post.return_value = response(200, {'has_permission': True})
        HRMPermissionClient.has_feature(self.user, 'nexora-ai')

        # Expire the normal entry but leave the longer grace copy.
        from authentication import permission_client
        permission_client._local_permission_cache.clear()
        cache.delete(HRMPermissionClient.cache_key(
            permission_client.CACHE_PREFIX, 'asha', 'nexora-ai', 'view', 4))

        self.post.return_value = response(503, text='down')
        self.assertTrue(HRMPermissionClient.has_feature(self.user, 'nexora-ai'))

    def test_with_nothing_cached_an_unreachable_hrm_raises(self):
        """No answer has ever been given, so there is nothing to fall back on
        and the caller must not be told "no"."""
        self.post.return_value = response(503, text='down')
        with self.assertRaises(PermissionCheckError):
            HRMPermissionClient.has_feature(self.user, 'nexora-ai')

    def test_the_grace_copy_repeats_a_denial_too(self):
        """It repeats HRM's last answer, whatever it was -- it is not a
        fallback to 'allowed'."""
        self.post.return_value = response(200, {'has_permission': False})
        HRMPermissionClient.has_feature(self.user, 'nexora-ai')

        from authentication import permission_client
        permission_client._local_permission_cache.clear()
        cache.delete(HRMPermissionClient.cache_key(
            permission_client.CACHE_PREFIX, 'asha', 'nexora-ai', 'view', 4))

        self.post.return_value = response(503, text='down')
        self.assertFalse(HRMPermissionClient.has_feature(self.user, 'nexora-ai'))

    def test_forget_clears_the_grace_copy_as_well(self):
        """A revoked grant must not survive in the fallback entry."""
        self.post.return_value = response(200, {'has_permission': True})
        HRMPermissionClient.has_feature(self.user, 'nexora-ai')
        HRMPermissionClient.forget(self.user, 'nexora-ai')

        from authentication import permission_client
        self.assertIsNone(cache.get(HRMPermissionClient.cache_key(
            GRACE_PREFIX, 'asha', 'nexora-ai', 'view', 4)))

        self.post.return_value = response(503, text='down')
        with self.assertRaises(PermissionCheckError):
            HRMPermissionClient.has_feature(self.user, 'nexora-ai')
