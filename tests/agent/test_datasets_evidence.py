"""query_dataset as Phase 4's first real evidence producer.

tests/agent/test_datasets_tool.py proves the formatting; these prove the two
things layered on top of it: a real call returns evidence HRM actually sent,
and a second call for the same conversation, provider, scope and period within
the provider's ttl is answered from that evidence instead of asking HRM again.

A real database is needed here -- unlike test_datasets_tool.py's
SimpleTestCase suite -- because evidence.reuse.find reads conversations.
Evidence. See datasets.py's own `_fetch` for why a failure in that lookup
never breaks a call that doesn't need reuse: this file is what proves the
success path, that file (still SimpleTestCase) is what proves the failure
path is harmless.
"""
from unittest import mock

from django.test import TestCase

from agent.tools.catalog import datasets
from agent.tools.registry import ToolContext
from agent.tools.results import Status
from authentication.access_client import AccessSnapshot
from conversations.models import Conversation, Evidence

ENVELOPE = {
    'data': {
        'totals': {
            'employees': 5, 'present': 20, 'absent': 2, 'late': 1,
            'on_leave': 0, 'working_days': 25, 'rate': 91.3,
            'rate_display': '91.3%', 'coverage': 96.0,
        },
        'watchlist': [],
        'data_quality': {'coverage_is_low': False},
    },
    'computed_at': '2026-09-29T10:00:00+00:00',
    'meta': {'provider': 'hr.attendance_summary', 'ttl_seconds': 300},
}


class DatasetEvidenceTests(TestCase):

    def setUp(self):
        self.conversation = Conversation.objects.create(user_id='11111111-1111-4111-8111-111111111111')

    def _context(self, **kwargs):
        kwargs.setdefault('user', None)
        kwargs.setdefault('user_token', 'token')
        kwargs.setdefault('conversation_id', str(self.conversation.id))
        kwargs.setdefault('company_reference_id', 4)
        kwargs.setdefault('access', AccessSnapshot(
            username='asha', permissions={'hr-dashboard': ['view']},
            companies=({'id': 4, 'name': 'Tanvir Constructions Ltd'},),
        ))
        return ToolContext(**kwargs)

    def test_a_real_call_returns_evidence_matching_what_hrm_sent(self):
        with mock.patch.object(datasets, 'get', return_value=ENVELOPE):
            result = datasets.query_dataset({'dataset': 'attendance_summary'}, self._context())

        self.assertEqual(result.status, Status.OK)
        self.assertEqual(len(result.evidence), 1)
        record = result.evidence[0]
        self.assertEqual(record.provider, 'hr.attendance_summary')
        self.assertEqual(record.service, 'hrm')
        self.assertEqual(record.ttl_seconds, 300)
        self.assertEqual(record.values, ENVELOPE['data'])
        self.assertIsNotNone(record.computed_at)

    def test_a_second_call_within_the_ttl_does_not_ask_hrm_again(self):
        context = self._context()
        with mock.patch.object(datasets, 'get', return_value=ENVELOPE) as mocked:
            first = datasets.query_dataset({'dataset': 'attendance_summary'}, context)
            self.assertEqual(mocked.call_count, 1)

            # The row loop.py would have written from `first.evidence` --
            # this test drives the tool directly, so it writes it itself.
            record = first.evidence[0]
            message = self._message()
            Evidence.objects.create(
                conversation=self.conversation, message=message,
                provider=record.provider, service=record.service,
                tool_name=record.tool_name, params=record.params,
                scope=record.scope, period_start=record.period_start,
                period_end=record.period_end, computed_at=record.computed_at,
                ttl_seconds=record.ttl_seconds, values=record.values,
                coverage=record.coverage,
            )

            second = datasets.query_dataset({'dataset': 'attendance_summary'}, context)
            self.assertEqual(mocked.call_count, 1, "a fresh HTTP call means reuse did not fire")

        self.assertEqual(second.status, Status.OK)
        self.assertEqual(second.text, first.text)
        # Nothing new was written for the reused call.
        self.assertEqual(second.evidence, ())

    def test_a_different_group_by_is_not_answered_from_the_others_cache(self):
        """Same dataset, same period, same scope, different `by` -- these are
        different questions and must not share a cached row."""
        context = self._context()
        breakdown_envelope = {
            **ENVELOPE,
            'data': {'by': 'department', 'rows': [{'key': 'Audit', 'rate': 80.0, 'rate_display': '80.0%'}]},
        }
        with mock.patch.object(datasets, 'get', return_value=breakdown_envelope) as mocked:
            department = datasets.query_dataset(
                {'dataset': 'attendance_breakdown', 'group_by': 'department'}, context,
            )
            message = self._message()
            record = department.evidence[0]
            Evidence.objects.create(
                conversation=self.conversation, message=message,
                provider=record.provider, service=record.service,
                tool_name=record.tool_name, params=record.params,
                scope=record.scope, period_start=record.period_start,
                period_end=record.period_end, computed_at=record.computed_at,
                ttl_seconds=record.ttl_seconds, values=record.values,
                coverage=record.coverage,
            )

            datasets.query_dataset(
                {'dataset': 'attendance_breakdown', 'group_by': 'location'}, context,
            )
            self.assertEqual(mocked.call_count, 2, "different group_by must fetch fresh, not reuse")

    def _message(self):
        from conversations.models import Message
        return Message.objects.create(conversation=self.conversation, role=Message.Role.ASSISTANT)
