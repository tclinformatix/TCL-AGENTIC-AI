"""The reuse rule, exactly: exact scope, exact period, inside the provider's
own ttl_seconds -- otherwise the tool runs again."""
from datetime import date, timedelta

from django.test import TestCase
from django.utils import timezone

from agent.evidence import reuse
from conversations.models import Conversation, Evidence, Message

OWNER_ID = '11111111-1111-4111-8111-111111111111'
SCOPE = {'company_reference_id': 4, 'location_ids': [1, 2]}
START = date(2026, 9, 1)
END = date(2026, 9, 30)


def _conversation_and_message():
    conversation = Conversation.objects.create(user_id=OWNER_ID)
    message = Message.objects.create(conversation=conversation, role=Message.Role.ASSISTANT)
    return conversation, message


def _evidence(conversation, message, **overrides):
    fields = dict(
        conversation=conversation, message=message, provider='attendance.summary',
        scope=SCOPE, period_start=START, period_end=END, ttl_seconds=300,
    )
    fields.update(overrides)
    return Evidence.objects.create(**fields)


class IsFreshTests(TestCase):

    def test_within_the_ttl_is_fresh(self):
        conversation, message = _conversation_and_message()
        row = _evidence(conversation, message, ttl_seconds=300)
        self.assertTrue(reuse.is_fresh(row, now=row.retrieved_at + timedelta(seconds=299)))

    def test_past_the_ttl_is_not_fresh(self):
        conversation, message = _conversation_and_message()
        row = _evidence(conversation, message, ttl_seconds=300)
        self.assertFalse(reuse.is_fresh(row, now=row.retrieved_at + timedelta(seconds=301)))

    def test_at_exactly_the_ttl_is_still_fresh(self):
        conversation, message = _conversation_and_message()
        row = _evidence(conversation, message, ttl_seconds=300)
        self.assertTrue(reuse.is_fresh(row, now=row.retrieved_at + timedelta(seconds=300)))

    def test_a_provider_that_never_caches_is_never_fresh(self):
        """`ttl_seconds is None` -- the provider's own `cache_ttl = None` --
        must not be reused just because the row is brand new."""
        conversation, message = _conversation_and_message()
        row = _evidence(conversation, message, ttl_seconds=None)
        self.assertFalse(reuse.is_fresh(row, now=row.retrieved_at))


class FindTests(TestCase):

    def test_an_exact_fresh_match_is_returned(self):
        conversation, message = _conversation_and_message()
        row = _evidence(conversation, message)
        found = reuse.find(
            conversation.id, 'attendance.summary', SCOPE, START, END,
            now=row.retrieved_at,
        )
        self.assertEqual(found, row)

    def test_a_different_provider_is_not_a_match(self):
        conversation, message = _conversation_and_message()
        _evidence(conversation, message, provider='workforce.summary')
        found = reuse.find(conversation.id, 'attendance.summary', SCOPE, START, END)
        self.assertIsNone(found)

    def test_a_different_period_is_not_a_match(self):
        conversation, message = _conversation_and_message()
        _evidence(conversation, message)
        found = reuse.find(
            conversation.id, 'attendance.summary', SCOPE,
            date(2026, 8, 1), date(2026, 8, 31),
        )
        self.assertIsNone(found)

    def test_a_wider_scope_is_not_a_match(self):
        """A row for three locations does not answer a request for one of
        them -- narrower and wider are both different questions."""
        conversation, message = _conversation_and_message()
        _evidence(conversation, message, scope={'company_reference_id': 4, 'location_ids': [1, 2, 3]})
        found = reuse.find(conversation.id, 'attendance.summary', SCOPE, START, END)
        self.assertIsNone(found)

    def test_an_expired_row_is_not_a_match(self):
        conversation, message = _conversation_and_message()
        row = _evidence(conversation, message, ttl_seconds=60)
        found = reuse.find(
            conversation.id, 'attendance.summary', SCOPE, START, END,
            now=row.retrieved_at + timedelta(seconds=61),
        )
        self.assertIsNone(found)

    def test_a_row_from_another_conversation_is_not_a_match(self):
        conversation, message = _conversation_and_message()
        _evidence(conversation, message)
        other = Conversation.objects.create(user_id=OWNER_ID)
        found = reuse.find(other.id, 'attendance.summary', SCOPE, START, END)
        self.assertIsNone(found)

    def test_the_most_recent_fresh_row_wins(self):
        conversation, message = _conversation_and_message()
        older = _evidence(conversation, message)
        newer = _evidence(conversation, message)
        found = reuse.find(conversation.id, 'attendance.summary', SCOPE, START, END)
        self.assertEqual(found, newer)
        self.assertNotEqual(found, older)
