"""The persistence half of work state: one row per conversation, gone with it."""
from django.test import TestCase

from conversations.models import Conversation, WorkState

OWNER_ID = '11111111-1111-4111-8111-111111111111'


class WorkStateModelTests(TestCase):
    def test_defaults_to_an_empty_dict(self):
        conversation = Conversation.objects.create(user_id=OWNER_ID)
        state = WorkState.objects.create(conversation=conversation)
        self.assertEqual(state.state, {})

    def test_is_reachable_from_the_conversation(self):
        conversation = Conversation.objects.create(user_id=OWNER_ID)
        WorkState.objects.create(conversation=conversation, state={'outcome': 'x'})
        self.assertEqual(conversation.work_state.state, {'outcome': 'x'})

    def test_deleting_the_conversation_deletes_its_work_state(self):
        conversation = Conversation.objects.create(user_id=OWNER_ID)
        WorkState.objects.create(conversation=conversation)
        conversation_id = conversation.id
        conversation.delete()
        self.assertFalse(WorkState.objects.filter(conversation_id=conversation_id).exists())

    def test_only_one_work_state_per_conversation(self):
        conversation = Conversation.objects.create(user_id=OWNER_ID)
        WorkState.objects.create(conversation=conversation)
        with self.assertRaises(Exception):
            WorkState.objects.create(conversation=conversation)
