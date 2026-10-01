"""How much of a conversation the model is shown, and what it costs.

These are the tests that keep a long-running chat session from growing without
bound -- in prompt cost, and therefore in CPU on the box running the model.
"""
from unittest import mock

from django.test import TestCase, override_settings
from django.utils import timezone

from agent.compaction import keep_recent, should_compact
from agent.context import attachment_context, build_messages
from agent.runtime import AgentRuntime
from conversations.models import Attachment, Conversation, Message


OWNER_ID = '11111111-1111-4111-8111-111111111111'


def make_conversation(turns=0, **kwargs):
    conversation = Conversation.objects.create(user_id=OWNER_ID, **kwargs)
    for index in range(turns):
        Message.objects.create(
            conversation=conversation,
            role='user' if index % 2 == 0 else 'assistant',
            content=f'message {index}',
            status='complete',
        )
    return conversation


class ContextTests(TestCase):

    def test_a_system_prompt_always_leads(self):
        messages = build_messages([])
        self.assertEqual(messages[0].role, 'system')

    def test_the_summary_is_included_when_there_is_one(self):
        conversation = make_conversation(summary='They asked about leave policy.')
        messages = build_messages([], conversation=conversation)
        joined = ' '.join(m.content for m in messages)
        self.assertIn('leave policy', joined)

    def test_the_summary_is_a_system_message_not_the_assistants_words(self):
        # Presenting it as the assistant's own speech invites the model to
        # quote it back at the user.
        conversation = make_conversation(summary='Earlier context.')
        summary_messages = [
            m for m in build_messages([], conversation=conversation)
            if 'Earlier context.' in m.content
        ]
        self.assertEqual(summary_messages[0].role, 'system')

    def test_failed_turns_are_not_replayed(self):
        # Replaying "the assistant errored" teaches the model to produce error
        # text.
        conversation = make_conversation()
        Message.objects.create(
            conversation=conversation, role='assistant',
            content='Something went wrong.', status='failed',
        )
        Message.objects.create(
            conversation=conversation, role='user', content='real question',
        )
        messages = build_messages(list(conversation.messages.all()))
        self.assertNotIn(
            'Something went wrong.', ' '.join(m.content for m in messages)
        )

    def test_attachment_text_is_labelled_and_bounded(self):
        conversation = make_conversation()
        attachment = Attachment(
            conversation=conversation, uploaded_by_id=OWNER_ID,
            original_name='report.pdf', content_type='application/pdf',
            size_bytes=1, extracted_text='x' * 50000,
        )
        with override_settings(MAX_EXTRACTED_TEXT_CHARS=100):
            text = attachment_context([attachment])
        self.assertIn('report.pdf', text)
        # Not just "truncated": where the rest is, so page 40 is one call away.
        self.assertIn('first 100 of 50000 characters', text)
        self.assertIn('read_attachment with start=100', text)
        self.assertLess(len(text), 1500)

    def _file(self, name='report.pdf', text='', status='done', earlier=False):
        attachment = Attachment(
            conversation=make_conversation(), uploaded_by_id=OWNER_ID,
            original_name=name, content_type='application/pdf', size_bytes=1,
            extracted_text=text, extraction_status=status,
        )
        attachment.earlier = earlier
        return attachment

    def test_a_file_with_no_text_is_still_named(self):
        """Leaving it out is what made the assistant say "the PDF has not come
        through in this chat" to somebody who had just attached it."""
        text = attachment_context([self._file('Casual_Leave.pdf')])
        self.assertIn('Casual_Leave.pdf', text)
        self.assertIn('Received', text)
        self.assertIn('do not say it did not come through', text)

    def test_a_file_still_being_read_says_so(self):
        text = attachment_context([self._file('scan.pdf', status='pending')])
        self.assertIn('still being read', text)

    def test_a_file_from_an_earlier_message_is_in_the_prompt(self):
        text = attachment_context([
            self._file('policy.pdf', text='Clause 4: ten days.', earlier=True),
        ])
        self.assertIn('EARLIER in this conversation', text)
        self.assertIn('Clause 4: ten days.', text)
        self.assertIn('never ask the user to attach a file that is listed here', text)

    def test_this_messages_files_come_before_earlier_ones(self):
        text = attachment_context([
            self._file('new.pdf', text='NEW TEXT'),
            self._file('old.pdf', text='OLD TEXT', earlier=True),
        ])
        self.assertLess(text.index('NEW TEXT'), text.index('OLD TEXT'))

    @override_settings(NEXORA_AI_CARRIED_ATTACHMENT_CHARS=10)
    def test_an_earlier_file_past_the_budget_is_named_not_dropped(self):
        text = attachment_context([
            self._file('a.pdf', text='x' * 10, earlier=True),
            self._file('b.pdf', text='y' * 50, earlier=True),
        ])
        self.assertIn('b.pdf', text)
        self.assertIn('read_attachment', text)
        self.assertNotIn('y' * 50, text)

    def test_a_file_is_a_document_to_talk_about_not_a_boq_to_import(self):
        """People attach contracts, policies and reports to ask about them."""
        text = attachment_context([self._file('lease.pdf', text='Rent: 40,000.')])
        self.assertIn('any kind of document', text)
        self.assertIn('Do not assume it is a BOQ', text)

    def test_no_files_is_no_block(self):
        self.assertEqual(attachment_context([]), '')


class CompactionTriggerTests(TestCase):

    @override_settings(CONVERSATION_COMPACT_AFTER_MESSAGES=10)
    def test_a_short_thread_is_not_compacted(self):
        self.assertFalse(should_compact(make_conversation(turns=4)))

    @override_settings(CONVERSATION_COMPACT_AFTER_MESSAGES=10)
    def test_a_long_thread_is(self):
        self.assertTrue(should_compact(make_conversation(turns=12)))

    @override_settings(CONVERSATION_COMPACT_AFTER_MESSAGES=10)
    def test_already_summarised_turns_do_not_count_again(self):
        # Otherwise every completed turn would re-queue compaction forever.
        conversation = make_conversation(turns=12)
        conversation.summary = 'covered'
        conversation.summary_through = timezone.now()
        conversation.save()
        self.assertFalse(should_compact(conversation))


@override_settings(LLM_PROVIDER='echo', CONVERSATION_KEEP_RECENT_MESSAGES=2)
class CompactionTaskTests(TestCase):

    def setUp(self):
        from agent.providers.registry import reset_instances
        reset_instances()
        self.addCleanup(reset_instances)

    def test_compaction_writes_a_summary_and_moves_the_cursor(self):
        from conversations.tasks import compact_conversation
        conversation = make_conversation(turns=10)

        compact_conversation(str(conversation.id))

        conversation.refresh_from_db()
        self.assertTrue(conversation.summary)
        self.assertIsNotNone(conversation.summary_through)

    def test_no_message_is_deleted(self):
        # The user still scrolls back through their real history; only what the
        # model is shown gets compacted.
        from conversations.tasks import compact_conversation
        conversation = make_conversation(turns=10)

        compact_conversation(str(conversation.id))

        self.assertEqual(conversation.messages.count(), 10)

    def test_the_most_recent_turns_stay_verbatim(self):
        # The summary answers "what has this been about"; it is poor at "what
        # did I just say", which is what most follow-ups ask.
        from conversations.tasks import compact_conversation
        conversation = make_conversation(turns=10)

        compact_conversation(str(conversation.id))
        conversation.refresh_from_db()

        uncovered = conversation.messages.filter(
            created_at__gt=conversation.summary_through
        ).count()
        self.assertEqual(uncovered, keep_recent())

    def test_running_it_twice_is_harmless(self):
        from conversations.tasks import compact_conversation
        conversation = make_conversation(turns=10)

        compact_conversation(str(conversation.id))
        conversation.refresh_from_db()
        first_cursor = conversation.summary_through

        self.assertEqual(compact_conversation(str(conversation.id)), 'nothing to compact')
        conversation.refresh_from_db()
        self.assertEqual(conversation.summary_through, first_cursor)

    def test_a_missing_conversation_does_not_raise(self):
        import uuid
        from conversations.tasks import compact_conversation
        self.assertEqual(compact_conversation(str(uuid.uuid4())), 'gone')


@override_settings(LLM_PROVIDER='echo', LLM_MAX_CONTEXT_MESSAGES=4)
class RuntimeHistoryTests(TestCase):

    def setUp(self):
        from agent.providers.registry import reset_instances
        reset_instances()
        self.addCleanup(reset_instances)

    def load(self, conversation):
        # async_to_sync, not asyncio.run: the latter runs the ORM call on an
        # unrelated thread with its own connection, which cannot see this
        # test's open transaction.
        from asgiref.sync import async_to_sync
        runtime = AgentRuntime(conversation=conversation, user=mock.Mock(id=OWNER_ID))
        return async_to_sync(runtime._load_history)()

    def test_history_is_capped(self):
        # An uncapped prompt makes the hundredth turn cost many times the
        # first, paid in CPU on a self-hosted model.
        conversation = make_conversation(turns=20)
        self.assertEqual(len(self.load(conversation)), 4)

    def test_history_is_the_most_recent_turns_oldest_first(self):
        conversation = make_conversation(turns=20)
        rows = self.load(conversation)
        self.assertEqual(rows[0].content, 'message 16')
        self.assertEqual(rows[-1].content, 'message 19')

    def test_summarised_turns_are_not_replayed(self):
        # They are already represented by the summary; replaying them would
        # pay for the same content twice.
        conversation = make_conversation(turns=10)
        fifth = conversation.messages.order_by('created_at')[4]
        conversation.summary = 'covered'
        conversation.summary_through = fifth.created_at
        conversation.save()

        contents = [row.content for row in self.load(conversation)]
        self.assertNotIn('message 0', contents)
        self.assertIn('message 9', contents)
