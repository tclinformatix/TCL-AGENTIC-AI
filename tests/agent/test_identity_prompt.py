"""What the model is told about the person it is talking to.

The feature is not "put the user's record in the prompt" -- that version is
expensive, creepy, and produces an assistant that opens every reply by reciting
someone's job title. It is "say who is asking, in as few tokens as possible,
with an instruction to use it only where it matters". These tests hold that
line, because every one of those properties is easy to lose in a one-line edit
to a string.
"""
from datetime import datetime
from unittest import mock

from django.test import TestCase
from django.utils import timezone

from agent.context import build_messages
from agent.identity import identity_message
from agent.runtime import AgentRuntime
from authentication.models import NexoraUser
from conversations.models import Conversation

OWNER_ID = '11111111-1111-4111-8111-111111111111'

PROFILE = {
    'full_name': 'Asha Rahman',
    'first_name': 'Asha',
    'employee_id': 'TCL-0042',
    'designation': 'Senior Accountant',
    'department': 'Finance',
    'company': 'TCL Informatix Ltd',
    'joined_on': '2023-01-12',
    'employment_status': 'Probation',
}


def make_user(**overrides):
    data = {'user_id': OWNER_ID, 'username': 'asha', 'employee_id': 'TCL-0042'}
    data.update(overrides)
    return NexoraUser(data)


class IdentityBlockTests(TestCase):

    def test_the_facts_that_change_an_answer_are_there(self):
        content = identity_message(make_user(), PROFILE).content
        for fact in ('Asha Rahman', 'TCL-0042', 'Senior Accountant',
                     'Finance', 'TCL Informatix Ltd', '2023-01-12'):
            self.assertIn(fact, content)

    def test_employment_status_is_there_because_it_changes_the_answer(self):
        # Probation and permanent do not have the same leave entitlement.
        self.assertIn('Probation', identity_message(make_user(), PROFILE).content)

    def test_it_says_what_to_call_them(self):
        # Without this a model addresses someone by whatever the name string
        # starts with, which for "Md. Farhan Tahmid" is "Md.".
        content = identity_message(
            make_user(),
            {**PROFILE, 'full_name': 'Md. Farhan Tahmid', 'first_name': 'Farhan'},
        ).content
        self.assertIn('address them as Farhan', content)

    def test_it_forbids_reciting_the_block(self):
        # The line that separates an assistant that knows you from one that
        # introduces you to yourself at the top of every reply.
        content = identity_message(make_user(), PROFILE).content.lower()
        self.assertIn('do not list them back', content)

    def test_it_says_not_to_ask_who_they_are(self):
        content = identity_message(make_user(), PROFILE).content.lower()
        self.assertIn('never ask them to confirm who they are', content)

    def test_it_carries_todays_date(self):
        # "How much leave do I have left this month" is unanswerable against a
        # model whose idea of today is the day its weights were frozen.
        fixed = timezone.make_aware(datetime(2026, 9, 20, 10, 0))
        content = identity_message(make_user(), PROFILE, now=fixed).content
        self.assertIn('20 September 2026', content)
        self.assertIn(timezone.get_current_timezone_name(), content)

    def test_it_stays_small(self):
        # Paid for again on every turn of every conversation, forever. A block
        # that grows into a paragraph is a bill that grows with it.
        content = identity_message(make_user(), PROFILE).content
        self.assertLess(len(content), 800)

    def test_it_is_a_system_message_not_something_the_user_said(self):
        self.assertEqual(identity_message(make_user(), PROFILE).role, 'system')

    def test_a_half_filled_record_produces_a_shorter_block_not_unknowns(self):
        content = identity_message(make_user(), {'full_name': 'Asha Rahman'}).content
        self.assertIn('Asha Rahman', content)
        self.assertNotIn('unknown', content.lower())
        self.assertNotIn('Company:', content)

    def test_without_a_profile_it_still_knows_who_is_signed_in(self):
        # HRM unreachable, or an account with no employee record. The username
        # and employee id came free with the token validation, and naming the
        # caller beats naming nobody.
        content = identity_message(make_user(), None).content
        self.assertIn('asha', content)
        self.assertIn('TCL-0042', content)

    def test_with_nothing_at_all_there_is_no_block(self):
        self.assertIsNone(identity_message(make_user(username='', employee_id=''), None))

    def test_there_is_no_block_without_a_user(self):
        self.assertIsNone(identity_message(None, PROFILE))


class PromptAssemblyTests(TestCase):

    def test_the_block_follows_the_system_prompt(self):
        messages = build_messages([], user=make_user(), profile=PROFILE)
        self.assertEqual(messages[0].role, 'system')
        self.assertIn('Asha Rahman', messages[1].content)

    def test_it_comes_before_the_summary(self):
        # Persona, then person, then what has been said. A long thread must not
        # be able to push the model's sense of who it is talking to out of the
        # window.
        conversation = Conversation.objects.create(
            user_id=OWNER_ID, summary='They asked about leave policy.'
        )
        messages = build_messages(
            [], conversation=conversation, user=make_user(), profile=PROFILE
        )
        joined = [m.content for m in messages]
        self.assertLess(
            next(i for i, c in enumerate(joined) if 'Asha Rahman' in c),
            next(i for i, c in enumerate(joined) if 'leave policy' in c),
        )

    def test_a_caller_nobody_named_costs_nothing(self):
        # build_messages is also called without a user -- by compaction, and by
        # the tests above. It must not invent a block.
        messages = build_messages([])
        self.assertEqual(len(messages), 1)


class RuntimeTests(TestCase):
    """The runtime is where the block actually reaches a generation."""

    def setUp(self):
        self.conversation = Conversation.objects.create(user_id=OWNER_ID)
        self.user = make_user()

    def test_the_profile_reaches_the_prompt(self):
        runtime = AgentRuntime(
            conversation=self.conversation, user=self.user, user_token='tok'
        )
        # Patched where the prompt is assembled, which is the agent loop --
        # the runtime fetches the profile and hands it on, but it no longer
        # builds the message list itself.
        with mock.patch('agent.runtime.profile_for', return_value=PROFILE):
            with mock.patch('agent.loop.build_messages',
                            side_effect=build_messages) as build:
                list(_drain(runtime))
        self.assertEqual(build.call_args.kwargs['profile'], PROFILE)
        self.assertIs(build.call_args.kwargs['user'], self.user)

    def test_the_lookup_uses_the_callers_token(self):
        runtime = AgentRuntime(
            conversation=self.conversation, user=self.user, user_token='asha-token'
        )
        with mock.patch('agent.runtime.profile_for', return_value=None) as lookup:
            list(_drain(runtime))
        self.assertEqual(lookup.call_args.kwargs['user_token'], 'asha-token')

    def test_a_failed_lookup_does_not_fail_the_reply(self):
        runtime = AgentRuntime(
            conversation=self.conversation, user=self.user, user_token='tok'
        )
        with mock.patch('agent.runtime.profile_for', return_value=None):
            events = list(_drain(runtime))
        self.assertNotIn('error', [event['event'] for event in events])
        self.assertIn('done', [event['event'] for event in events])


def _drain(runtime):
    """Run the async runtime to completion from a synchronous test."""
    from asgiref.sync import async_to_sync

    async def collect():
        return [event async for event in runtime.stream(None)]

    return async_to_sync(collect)()
