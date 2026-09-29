"""The persistence half of evidence: rows tied to a conversation and a turn,
gone with either -- see conversations.models.Evidence's docstring."""
from django.test import TestCase

from conversations.models import Conversation, Evidence, Message

OWNER_ID = '11111111-1111-4111-8111-111111111111'


def _conversation_and_message():
    conversation = Conversation.objects.create(user_id=OWNER_ID)
    message = Message.objects.create(conversation=conversation, role=Message.Role.ASSISTANT)
    return conversation, message


class EvidenceModelTests(TestCase):

    def test_defaults_are_empty_not_none(self):
        conversation, message = _conversation_and_message()
        row = Evidence.objects.create(conversation=conversation, message=message, provider='attendance.summary')
        self.assertEqual(row.params, {})
        self.assertEqual(row.scope, {})
        self.assertEqual(row.values, {})
        self.assertEqual(row.derived_from, [])
        self.assertIsNone(row.coverage)
        self.assertIsNone(row.ttl_seconds)

    def test_is_reachable_from_the_conversation_and_the_message(self):
        conversation, message = _conversation_and_message()
        row = Evidence.objects.create(conversation=conversation, message=message, provider='attendance.summary')
        self.assertIn(row, conversation.evidence.all())
        self.assertIn(row, message.evidence.all())

    def test_deleting_the_conversation_deletes_its_evidence(self):
        conversation, message = _conversation_and_message()
        Evidence.objects.create(conversation=conversation, message=message, provider='attendance.summary')
        conversation_id = conversation.id
        conversation.delete()
        self.assertFalse(Evidence.objects.filter(conversation_id=conversation_id).exists())

    def test_deleting_the_message_deletes_its_evidence(self):
        conversation, message = _conversation_and_message()
        Evidence.objects.create(conversation=conversation, message=message, provider='attendance.summary')
        message.delete()
        self.assertFalse(Evidence.objects.filter(conversation=conversation).exists())

    def test_a_conversation_may_hold_more_than_one_row(self):
        conversation, message = _conversation_and_message()
        Evidence.objects.create(conversation=conversation, message=message, provider='attendance.summary')
        Evidence.objects.create(conversation=conversation, message=message, provider='workforce.summary')
        self.assertEqual(conversation.evidence.count(), 2)
