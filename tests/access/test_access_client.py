"""Asking HRM what a person may do and see.

One call per person per turn, cached hard. The tests that matter here are not
about the happy path -- they are about the three ways this could be wrong in a
direction that hurts somebody:

* **"We could not ask" must never become "you may do nothing."** Every other
  client in this service degrades to ``None`` and carries on. This one raises,
  because an empty permission map would be rendered to a payroll manager as a
  confident sentence telling them they have lost access they still hold.
* **A revocation must land quickly.** The cache key carries HRM's permission
  version, so a change anywhere in the suite retires the snapshot rather than
  waiting out a TTL.
* **A degraded snapshot must be marked as such**, because writes are refused
  while it is set.
"""
import json
from unittest import mock

from django.core.cache import cache
from django.test import SimpleTestCase, override_settings

from authentication import access_client
from authentication.access_client import (
    AccessSnapshot,
    AccessUnavailable,
    snapshot_for,
)
from authentication.models import NexoraUser

PAYLOAD = {
    'user': 'farhan',
    'user_id': '33333333-3333-4333-8333-333333333333',
    'employee_id': 'TCL10104',
    'is_superuser': False,
    'permissions': {'employee-leave': ['view'], 'record-attendance': ['view']},
    'companies': [{'id': 4, 'name': 'Tanvir Constructions Ltd'}],
    'locations': [
        {'id': 3, 'name': 'Gazipur Plant', 'company_id': 4},
        {'id': 7, 'name': 'Savar Site', 'company_id': 4},
    ],
    'version': 'v1',
}


def a_user():
    return NexoraUser({
        'user_id': '33333333-3333-4333-8333-333333333333',
        'username': 'farhan',
        'employee_id': 'TCL10104',
        'company_reference_id': 4,
    })


class FakeResponse:
    def __init__(self, status_code=200, payload=None, text=''):
        self.status_code = status_code
        self._payload = payload
        self.text = text or json.dumps(payload or {})

    def json(self):
        if self._payload is None:
            raise ValueError('not json')
        return self._payload


@override_settings(HRM_BASE_URL='http://hrm.test', SERVICE_AUTH_SECRET='s',
                   SERVICE_NAME='nexora_ai')
class SnapshotTests(SimpleTestCase):

    def setUp(self):
        # The per-process cache is a module global and outlives a test. Without
        # clearing it, a snapshot stored under version 'v1' by an earlier test
        # is served here and the call this test is counting never happens.
        access_client._local.clear()
        cache.clear()
        self.user = a_user()

    def _session(self, *responses):
        session = mock.Mock()
        session.post.side_effect = list(responses)
        return mock.patch.object(access_client, 'get_session', return_value=session), session

    def test_a_snapshot_is_built_from_hrms_answer(self):
        patch, _ = self._session(
            FakeResponse(payload={'version': 'v1'}),   # version
            FakeResponse(payload=PAYLOAD),             # snapshot
        )
        with patch:
            snapshot = snapshot_for(self.user)

        self.assertTrue(snapshot.has('employee-leave', 'view'))
        self.assertFalse(snapshot.has('employee-leave', 'create'))
        self.assertEqual(snapshot.location_ids, [3, 7])
        self.assertEqual(snapshot.location_name(7), 'Savar Site')
        self.assertFalse(snapshot.degraded)

    def test_the_second_call_does_not_reach_hrm(self):
        patch, session = self._session(
            FakeResponse(payload={'version': 'v1'}),
            FakeResponse(payload=PAYLOAD),
        )
        with patch:
            snapshot_for(self.user)
            snapshot_for(self.user)

        # Two calls on the first pass (version, snapshot), nothing on the second.
        self.assertEqual(session.post.call_count, 2)

    def test_a_new_permission_version_retires_the_cache(self):
        """A revocation in HRM must not wait out this service's TTL."""
        patch, session = self._session(
            FakeResponse(payload={'version': 'v1'}),
            FakeResponse(payload=PAYLOAD),
            FakeResponse(payload={'version': 'v2'}),
            FakeResponse(payload={**PAYLOAD, 'permissions': {}}),
        )
        with patch:
            first = snapshot_for(self.user)
            cache.delete(access_client.VERSION_KEY)
            access_client._local.delete(
                access_client._cache_key(access_client.CACHE_PREFIX,
                                         'farhan', 4, 'v1')
            )
            second = snapshot_for(self.user)

        self.assertTrue(first.has('employee-leave', 'view'))
        self.assertFalse(second.has('employee-leave', 'view'))


@override_settings(HRM_BASE_URL='http://hrm.test', SERVICE_AUTH_SECRET='s',
                   SERVICE_NAME='nexora_ai')
class FailureTests(SimpleTestCase):
    """The distinction this whole module exists to preserve."""

    def setUp(self):
        # The per-process cache is a module global and outlives a test. Without
        # clearing it, a snapshot stored under version 'v1' by an earlier test
        # is served here and the call this test is counting never happens.
        access_client._local.clear()
        cache.clear()
        self.user = a_user()

    def _fails_with(self, response):
        session = mock.Mock()
        session.post.side_effect = [
            FakeResponse(payload={'version': 'v1'}),
            response,
        ]
        return mock.patch.object(access_client, 'get_session', return_value=session)

    def test_a_500_raises_rather_than_returning_nothing(self):
        with self._fails_with(FakeResponse(status_code=500, text='boom')):
            with self.assertRaises(AccessUnavailable):
                snapshot_for(self.user)

    def test_an_unreadable_body_raises(self):
        with self._fails_with(FakeResponse(payload=None)):
            with self.assertRaises(AccessUnavailable):
                snapshot_for(self.user)

    def test_a_body_without_permissions_raises(self):
        """Absent is not empty.

        A response missing the key must not be cached as a person holding
        nothing -- that is indistinguishable, downstream, from a real denial.
        """
        with self._fails_with(FakeResponse(payload={'user': 'farhan'})):
            with self.assertRaises(AccessUnavailable):
                snapshot_for(self.user)

    def test_a_404_raises_rather_than_caching_an_empty_set(self):
        """HRM not knowing the user is usually a brand new employee record."""
        with self._fails_with(FakeResponse(status_code=404)):
            with self.assertRaises(AccessUnavailable):
                snapshot_for(self.user)

    def test_a_user_with_no_identifier_raises(self):
        nobody = NexoraUser({'user_id': PAYLOAD['user_id'], 'username': ''})
        with self.assertRaises(AccessUnavailable):
            snapshot_for(nobody)


@override_settings(HRM_BASE_URL='http://hrm.test', SERVICE_AUTH_SECRET='s',
                   SERVICE_NAME='nexora_ai')
class GraceTests(SimpleTestCase):
    """HRM's last answer, while HRM is down."""

    def setUp(self):
        # The per-process cache is a module global and outlives a test. Without
        # clearing it, a snapshot stored under version 'v1' by an earlier test
        # is served here and the call this test is counting never happens.
        access_client._local.clear()
        cache.clear()
        self.user = a_user()

    def test_the_last_answer_is_reused_and_marked_degraded(self):
        session = mock.Mock()
        session.post.side_effect = [
            FakeResponse(payload={'version': 'v1'}),
            FakeResponse(payload=PAYLOAD),
            FakeResponse(payload={'version': 'v2'}),
            FakeResponse(status_code=503),
        ]
        with mock.patch.object(access_client, 'get_session', return_value=session):
            snapshot_for(self.user)
            cache.delete(access_client.VERSION_KEY)
            access_client._local.delete(
                access_client._cache_key(access_client.CACHE_PREFIX,
                                         'farhan', 4, 'v1')
            )
            degraded = snapshot_for(self.user)

        self.assertTrue(degraded.has('employee-leave', 'view'))
        self.assertTrue(degraded.degraded)


class SnapshotObjectTests(SimpleTestCase):
    """The lookups the rest of the agent relies on."""

    def setUp(self):
        self.snapshot = AccessSnapshot(
            username='farhan',
            permissions=PAYLOAD['permissions'],
            companies=PAYLOAD['companies'],
            locations=PAYLOAD['locations'],
        )

    def test_a_superuser_holds_everything(self):
        root = AccessSnapshot(username='root', is_superuser=True, permissions={})
        self.assertTrue(root.has('anything-at-all', 'delete'))

    def test_locations_are_filtered_by_company(self):
        elsewhere = AccessSnapshot(
            username='x',
            locations=[{'id': 9, 'name': 'Other Yard', 'company_id': 11}],
        )
        self.assertEqual(elsewhere.locations_in(4), [])
        self.assertEqual(len(elsewhere.locations_in(11)), 1)

    def test_an_unknown_location_id_renders_as_itself(self):
        """Never a crash and never a wrong name in front of a user."""
        self.assertEqual(self.snapshot.location_name(999), '999')

    def test_may_see_location_compares_as_strings(self):
        """Ids arrive as ints from HRM and as strings from a model's arguments."""
        self.assertTrue(self.snapshot.may_see_location('3'))
        self.assertTrue(self.snapshot.may_see_location(3))
        self.assertFalse(self.snapshot.may_see_location(99))
