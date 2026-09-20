"""Naming a thread, and who gets the last word about it.

A sidebar full of "Untitled conversation" is useless, so threads name
themselves. But a name the user chose has to beat a name the model produced,
every time and permanently -- an assistant that renames your thread back
overnight is an assistant that does not listen, and it is the exact bug this
gets wrong by default, because titling runs in the background and arrives after
the rename.
"""
from unittest import mock

from django.test import TestCase
from django.urls import reverse

from conversations.models import Conversation, Message
from conversations.tasks import clean_title, generate_conversation_title

from .test_api import MY_ID, AuthenticatedAPITestCase


def rename_url(conversation):
    return reverse('conversations:conversation-detail', args=[conversation.id])


class RenameTests(AuthenticatedAPITestCase):

    def setUp(self):
        super().setUp()
        self.conversation = Conversation.objects.create(
            user_id=MY_ID, title='Leave balance question'
        )

    def test_a_user_can_rename_their_thread(self):
        response = self.client.patch(
            rename_url(self.conversation),
            {'title': 'Q3 payroll queries'},
            content_type='application/json',
            **self.auth,
        )
        self.assertEqual(response.status_code, 200)
        self.conversation.refresh_from_db()
        self.assertEqual(self.conversation.title, 'Q3 payroll queries')

    def test_a_rename_is_recorded_as_theirs(self):
        # The flag the background titler reads. Without it, "has a title" is
        # the only signal, and that cannot tell a name someone chose from one
        # the model produced.
        self.client.patch(
            rename_url(self.conversation), {'title': 'Mine'},
            content_type='application/json', **self.auth,
        )
        self.conversation.refresh_from_db()
        self.assertEqual(
            self.conversation.title_source, Conversation.TitleSource.USER
        )

    def test_the_response_is_the_sidebar_row_not_the_transcript(self):
        # Renaming redraws one row. Shipping the whole conversation back to do
        # it would make the cheapest action in the panel the heaviest request.
        Message.objects.create(
            conversation=self.conversation, role='user', content='hello',
        )
        response = self.client.patch(
            rename_url(self.conversation), {'title': 'Mine'},
            content_type='application/json', **self.auth,
        )
        self.assertNotIn('messages', response.json())
        self.assertEqual(response.json()['title'], 'Mine')

    def test_a_title_is_flattened_to_one_line(self):
        # It lands in a narrow sidebar row. A pasted paragraph would break the
        # list rather than name anything.
        self.client.patch(
            rename_url(self.conversation),
            {'title': '  Payroll\n\n   for   March  '},
            content_type='application/json', **self.auth,
        )
        self.conversation.refresh_from_db()
        self.assertEqual(self.conversation.title, 'Payroll for March')

    def test_an_overlong_title_is_refused_rather_than_truncated(self):
        response = self.client.patch(
            rename_url(self.conversation), {'title': 'x' * 400},
            content_type='application/json', **self.auth,
        )
        self.assertEqual(response.status_code, 400)

    def test_clearing_the_title_hands_it_back_to_the_auto_namer(self):
        # The only sensible reading of someone emptying the box: not "call this
        # thread nothing" but "you name it".
        self.client.patch(
            rename_url(self.conversation), {'title': 'Mine'},
            content_type='application/json', **self.auth,
        )
        with mock.patch(
            'conversations.views.generate_conversation_title.delay'
        ) as queued:
            self.client.patch(
                rename_url(self.conversation), {'title': ''},
                content_type='application/json', **self.auth,
            )
        self.conversation.refresh_from_db()
        self.assertEqual(self.conversation.title, '')
        self.assertEqual(
            self.conversation.title_source, Conversation.TitleSource.AUTO
        )
        queued.assert_called_once()

    def test_nothing_but_the_title_can_be_written(self):
        # Everything else on a conversation is a record of what happened in it.
        self.client.patch(
            rename_url(self.conversation),
            {'title': 'Mine', 'message_count': 9999, 'status': 'archived'},
            content_type='application/json', **self.auth,
        )
        self.conversation.refresh_from_db()
        self.assertEqual(self.conversation.message_count, 0)
        self.assertEqual(self.conversation.status, Conversation.Status.ACTIVE)

    def test_cannot_rename_someone_elses_thread(self):
        self.as_other_user()
        response = self.client.patch(
            rename_url(self.conversation), {'title': 'Mine now'},
            content_type='application/json', **self.auth,
        )
        # Not found rather than forbidden: a 403 would confirm the id exists.
        self.assertEqual(response.status_code, 404)
        self.conversation.refresh_from_db()
        self.assertEqual(self.conversation.title, 'Leave balance question')

    def test_a_conversation_cannot_be_replaced_wholesale(self):
        response = self.client.put(
            rename_url(self.conversation), {'title': 'Mine'},
            content_type='application/json', **self.auth,
        )
        self.assertEqual(response.status_code, 405)


class AutoTitleTests(TestCase):
    """The background namer, and the one thing it must never do."""

    def setUp(self):
        self.conversation = Conversation.objects.create(user_id=MY_ID)
        Message.objects.create(
            conversation=self.conversation, role='user',
            content='How many casual leave days do I have left this year?',
        )

    def test_an_untitled_thread_gets_a_name(self):
        result = generate_conversation_title(str(self.conversation.id))
        self.conversation.refresh_from_db()
        self.assertTrue(self.conversation.title)
        self.assertEqual(self.conversation.title, result)

    def test_a_renamed_thread_is_left_alone(self):
        # The regression this whole flag exists for: titling is queued after a
        # turn completes, so it arrives *after* a rename and would otherwise
        # overwrite it.
        self.conversation.title = 'My leave questions'
        self.conversation.title_source = Conversation.TitleSource.USER
        self.conversation.save()

        generate_conversation_title(str(self.conversation.id))
        self.conversation.refresh_from_db()
        self.assertEqual(self.conversation.title, 'My leave questions')

    def test_a_rename_that_lands_mid_titling_still_wins(self):
        # Naming costs a model call, and a person can rename the thread in the
        # seconds it takes. The write is conditional so the last word is theirs
        # regardless of which finishes first. The patch below stands in for
        # that timing: the task has its answer and has not written it yet.
        def rename_then_clean(text, words=None):
            Conversation.objects.filter(pk=self.conversation.pk).update(
                title='Mine', title_source=Conversation.TitleSource.USER,
            )
            return 'A model title'

        with mock.patch('conversations.tasks.clean_title',
                        side_effect=rename_then_clean):
            result = generate_conversation_title(str(self.conversation.id))

        self.conversation.refresh_from_db()
        self.assertEqual(self.conversation.title, 'Mine')
        self.assertEqual(result, 'renamed while titling')

    def test_a_model_that_is_down_falls_back_to_the_users_own_words(self):
        from agent.providers import ProviderError

        with mock.patch('agent.providers.echo.EchoProvider.complete',
                        side_effect=ProviderError('no model')):
            generate_conversation_title(str(self.conversation.id))

        self.conversation.refresh_from_db()
        # An untitled row is worse than an imperfect title -- but the fallback
        # has to be a label, not the whole message spilling out of the list.
        self.assertTrue(self.conversation.title)
        self.assertLessEqual(len(self.conversation.title.split(' ')), 9)

    def test_an_empty_thread_is_not_named(self):
        empty = Conversation.objects.create(user_id=MY_ID)
        self.assertEqual(generate_conversation_title(str(empty.id)), 'nothing to title')


class CleanTitleTests(TestCase):

    def test_a_chatty_model_gets_trimmed_to_its_first_line(self):
        self.assertEqual(
            clean_title('Sure! Here is a title\nCasual leave balance'),
            'Sure! Here is a title',
        )

    def test_quotes_and_trailing_punctuation_go(self):
        self.assertEqual(clean_title('"Casual leave balance."'), 'Casual leave balance')

    def test_the_fallback_is_cut_to_a_label(self):
        long_question = 'How many casual leave days do I have left in this calendar year'
        self.assertEqual(
            clean_title(long_question, words=8),
            'How many casual leave days do I have...',
        )

    def test_nothing_in_nothing_out(self):
        self.assertEqual(clean_title(''), '')
        self.assertEqual(clean_title(None), '')


class ProfileWarmingTests(AuthenticatedAPITestCase):
    """Opening the panel pays for the identity lookup, so a reply never does."""

    def test_opening_the_panel_queues_the_lookup(self):
        # The one moment with time to spare: the person still has to read the
        # sidebar and type. By their first message it is a cache hit.
        with mock.patch('conversations.views.warm_user_profile.delay') as warm:
            self.client.get(reverse('conversations:conversation-list'), **self.auth)
        warm.assert_called_once()

    def test_the_token_travels_as_a_vault_handle_not_a_jwt(self):
        # Task arguments go into the broker and the result backend. A bearer
        # credential does not belong in either.
        with mock.patch('conversations.views.warm_user_profile.delay') as warm:
            self.client.get(reverse('conversations:conversation-list'), **self.auth)
        handle = warm.call_args.args[1]
        self.assertNotIn('test-token', handle)

    def test_an_already_cached_profile_queues_nothing(self):
        with mock.patch('conversations.views.profile_is_cached', return_value=True):
            with mock.patch('conversations.views.warm_user_profile.delay') as warm:
                self.client.get(
                    reverse('conversations:conversation-list'), **self.auth
                )
        warm.assert_not_called()

    def test_a_broker_that_is_down_does_not_break_the_panel(self):
        # The runtime will fetch the profile inline instead. A sidebar that
        # 500s because Celery is unreachable would be a far worse trade.
        with mock.patch('conversations.views.warm_user_profile.delay',
                        side_effect=RuntimeError('no broker')):
            response = self.client.get(
                reverse('conversations:conversation-list'), **self.auth
            )
        self.assertEqual(response.status_code, 200)
