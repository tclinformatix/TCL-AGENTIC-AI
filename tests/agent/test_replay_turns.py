"""``replay_turns`` sorts a stored turn into the right bucket.

The command is the Phase 0 diagnosis: before anything about request
understanding changes, we need a count of why today's turns go wrong. These
tests pin the bucket a turn lands in against a synthetic ``grounding`` record,
so a change to the module cannot silently change what the baseline means
without a test noticing.
"""
import csv
import io
import os
import tempfile

from django.core.management import call_command
from django.test import TestCase

from conversations.models import Conversation, Message

OWNER_ID = '11111111-1111-4111-8111-111111111111'


def make_turn(conversation, user_text, grounding, **kwargs):
    Message.objects.create(
        conversation=conversation, role=Message.Role.USER, content=user_text,
        status=Message.Status.COMPLETE,
    )
    return Message.objects.create(
        conversation=conversation, role=Message.Role.ASSISTANT, content='reply',
        status=Message.Status.COMPLETE, grounding=grounding, **kwargs,
    )


def run_replay(**options):
    fd, path = tempfile.mkstemp(suffix='.csv')
    os.close(fd)
    try:
        call_command('replay_turns', output=path, stderr=io.StringIO(), **options)
        with open(path, newline='') as handle:
            return list(csv.DictReader(handle))
    finally:
        os.remove(path)


class ReplayTurnsTests(TestCase):
    def setUp(self):
        self.conversation = Conversation.objects.create(user_id=OWNER_ID)

    def test_a_turn_with_no_grounding_is_its_own_bucket(self):
        make_turn(self.conversation, 'hello', grounding=None)
        rows = run_replay()
        self.assertEqual(rows[0]['bucket'], 'no_ledger')

    def test_small_talk_is_not_counted_as_a_miss(self):
        make_turn(self.conversation, 'thanks!', {
            'tools_offered': [], 'calls': [], 'violations': [],
        })
        rows = run_replay()
        self.assertEqual(rows[0]['bucket'], 'small_talk')

    def test_a_data_request_with_nothing_offered_is_a_miss(self):
        make_turn(self.conversation, 'how many people bunked yesterday', {
            'tools_offered': [], 'calls': [], 'violations': [],
        })
        rows = run_replay()
        self.assertIn(rows[0]['bucket'], ('routing_miss', 'unsupported'))

    def test_an_unmistakable_leave_request_with_nothing_offered_is_a_routing_miss(self):
        make_turn(self.conversation, 'who is on leave today', {
            'tools_offered': [], 'calls': [], 'violations': [],
        })
        rows = run_replay()
        self.assertEqual(rows[0]['bucket'], 'routing_miss')

    def test_offered_but_never_called_is_wrong_tool(self):
        make_turn(self.conversation, 'apply for leave', {
            'tools_offered': ['apply_for_leave'], 'calls': [], 'violations': [],
        })
        rows = run_replay()
        self.assertEqual(rows[0]['bucket'], 'wrong_tool')

    def test_a_denied_call_is_denied_even_with_other_statuses(self):
        make_turn(self.conversation, 'approve this', {
            'tools_offered': ['approve_leave_request'],
            'calls': [{'tool': 'approve_leave_request', 'status': 'denied'}],
            'violations': [],
        })
        rows = run_replay()
        self.assertEqual(rows[0]['bucket'], 'denied')

    def test_a_suppressed_sentence_is_a_violation_before_anything_else(self):
        make_turn(self.conversation, 'apply for leave', {
            'tools_offered': ['apply_for_leave'],
            'calls': [{'tool': 'apply_for_leave', 'status': 'ok'}],
            'violations': [{'claim': 'applied', 'sentence': 'Done.'}],
        })
        rows = run_replay()
        self.assertEqual(rows[0]['bucket'], 'violation')

    def test_evidence_with_no_problems_is_ok(self):
        make_turn(self.conversation, 'what is my leave balance', {
            'tools_offered': ['leave_balance'],
            'calls': [{'tool': 'leave_balance', 'status': 'ok'}],
            'violations': [],
        })
        rows = run_replay()
        self.assertEqual(rows[0]['bucket'], 'ok')

    def test_since_days_excludes_old_turns(self):
        turn = make_turn(self.conversation, 'hi', {
            'tools_offered': [], 'calls': [], 'violations': [],
        })
        Message.objects.filter(pk=turn.pk).update(
            created_at=turn.created_at.replace(year=2000)
        )
        rows = run_replay(since_days=1)
        self.assertEqual(rows, [])

    def test_a_multi_turn_conversation_pairs_each_reply_with_its_own_question(self):
        make_turn(self.conversation, 'who is on leave today', {
            'tools_offered': ['who_is_on_leave'],
            'calls': [{'tool': 'who_is_on_leave', 'status': 'ok'}],
            'violations': [],
        })
        make_turn(self.conversation, 'and next week?', {
            'tools_offered': ['who_is_on_leave'],
            'calls': [{'tool': 'who_is_on_leave', 'status': 'ok'}],
            'violations': [],
        })
        rows = run_replay()
        self.assertEqual(rows[0]['user_text'], 'who is on leave today')
        self.assertEqual(rows[1]['user_text'], 'and next week?')
