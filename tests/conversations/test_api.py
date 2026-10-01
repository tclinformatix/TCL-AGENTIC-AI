"""The chat API, including the session/resume behaviour."""
import asyncio
import json
from unittest import mock

from django.test import AsyncClient, TestCase, TransactionTestCase, override_settings
from django.urls import reverse

from authentication.models import NexoraUser
from authentication.permission_client import HRMPermissionClient
from authentication.profile_client import HRMProfileClient
from conversations.models import Conversation, Message

# Real HRM user ids are UUIDs, not integers -- HRM's User model uses
# `id = models.UUIDField(primary_key=True)`. Using integers here would make the
# suite pass against a schema the real service cannot store.
MY_ID = '11111111-1111-4111-8111-111111111111'
THEIR_ID = '99999999-9999-4999-8999-999999999999'

USER_DATA = {
    'valid': True,
    'user_id': MY_ID,
    'username': 'asha',
    'company_reference_id': 4,
    'permissions': [],
    'groups': [],
}
OTHER_USER = {**USER_DATA, 'user_id': THEIR_ID, 'username': 'someone-else'}


class AuthenticatedAPITestCase(TestCase):
    """Base that makes the client speak as a validated HRM user."""

    user_data = USER_DATA

    def setUp(self):
        patcher = mock.patch('authentication.middleware.HRMAuthClient.validate_token')
        self.validate = patcher.start()
        self.addCleanup(patcher.stop)
        self.validate.return_value = dict(self.user_data)

        drf_patcher = mock.patch('authentication.drf_auth.HRMAuthClient.validate_token')
        self.drf_validate = drf_patcher.start()
        self.addCleanup(drf_patcher.stop)
        self.drf_validate.return_value = dict(self.user_data)

        # Every endpoint here is gated on the `nexora-ai` feature, which HRM
        # owns. These tests are about the chat API, not about the gate, so the
        # user holds it -- stated explicitly rather than left to a default, so
        # the gate being removed would not quietly stop being exercised.
        # tests/access/ is where the gate itself is tested.
        perm_patcher = mock.patch.object(
            HRMPermissionClient, 'has_feature', return_value=True
        )
        self.has_feature = perm_patcher.start()
        self.addCleanup(perm_patcher.stop)

        # The identity cache is process-global and keyed by user id, and every
        # test in this file is the same user. Sending a message reaches for a
        # profile, finds the mesh refused (this suite is offline), and
        # remembers that -- so without this, one test's cached "HRM had
        # nothing" silently decides what a later test sees.
        for user_id in (MY_ID, THEIR_ID):
            HRMProfileClient.forget(user_id)
            self.addCleanup(HRMProfileClient.forget, user_id)

        self.auth = {'HTTP_AUTHORIZATION': 'Bearer test-token'}

    def as_other_user(self):
        self.validate.return_value = dict(OTHER_USER)
        self.drf_validate.return_value = dict(OTHER_USER)


class ConversationTests(AuthenticatedAPITestCase):

    def test_create_a_conversation(self):
        response = self.client.post(
            reverse('conversations:conversation-list'), **self.auth
        )
        self.assertEqual(response.status_code, 201)
        conversation = Conversation.objects.get(id=response.json()['id'])
        self.assertEqual(str(conversation.user_id), MY_ID)

    def test_company_is_stamped_at_creation(self):
        # Not looked up later: transferring someone between companies must not
        # retroactively move their history into the new company's scope.
        self.client.post(reverse('conversations:conversation-list'), **self.auth)
        self.assertEqual(Conversation.objects.get().company_reference_id, 4)

    def test_list_shows_only_my_conversations(self):
        Conversation.objects.create(user_id=MY_ID, title='Mine')
        Conversation.objects.create(user_id=THEIR_ID, title='Not mine')

        response = self.client.get(reverse('conversations:conversation-list'), **self.auth)
        titles = [row['title'] for row in response.json()['results']]
        self.assertEqual(titles, ['Mine'])

    def test_another_users_conversation_is_not_found(self):
        # Not merely refused: a 404 does not confirm that the id exists.
        theirs = Conversation.objects.create(user_id=THEIR_ID, title='Theirs')
        response = self.client.get(
            reverse('conversations:conversation-detail', args=[theirs.id]), **self.auth
        )
        self.assertEqual(response.status_code, 404)

    def test_detail_returns_the_transcript_so_a_session_can_resume(self):
        conversation = Conversation.objects.create(user_id=MY_ID, title='Yesterday')
        Message.objects.create(conversation=conversation, role='user', content='hello')
        Message.objects.create(conversation=conversation, role='assistant', content='hi')

        response = self.client.get(
            reverse('conversations:conversation-detail', args=[conversation.id]), **self.auth
        )
        messages = response.json()['messages']
        self.assertEqual([m['content'] for m in messages], ['hello', 'hi'])

    def test_archived_conversations_are_hidden_by_default(self):
        Conversation.objects.create(user_id=MY_ID, title='Old', status='archived')
        Conversation.objects.create(user_id=MY_ID, title='Current')

        response = self.client.get(reverse('conversations:conversation-list'), **self.auth)
        self.assertEqual([r['title'] for r in response.json()['results']], ['Current'])

        response = self.client.get(
            reverse('conversations:conversation-list') + '?include_archived=true', **self.auth
        )
        self.assertEqual(len(response.json()['results']), 2)

    def test_delete_archives_rather_than_destroys(self):
        # Clearing the sidebar is not a request to destroy the record of what
        # someone was told.
        conversation = Conversation.objects.create(user_id=MY_ID)
        self.client.delete(
            reverse('conversations:conversation-detail', args=[conversation.id]), **self.auth
        )
        conversation.refresh_from_db()
        self.assertEqual(conversation.status, 'archived')
        self.assertTrue(Conversation.objects.filter(id=conversation.id).exists())


@override_settings(LLM_PROVIDER='echo')
class MessageTests(AuthenticatedAPITestCase):

    def setUp(self):
        super().setUp()
        from agent.providers.registry import reset_instances
        reset_instances()
        self.addCleanup(reset_instances)
        self.conversation = Conversation.objects.create(user_id=MY_ID)
        self.url = reverse('conversations:message-create', args=[self.conversation.id])

    def test_sending_a_message_stores_both_turns(self):
        response = self.client.post(
            self.url, data=json.dumps({'content': 'hello there'}),
            content_type='application/json', **self.auth,
        )
        self.assertEqual(response.status_code, 201)
        roles = list(
            Message.objects.filter(conversation=self.conversation)
            .order_by('created_at').values_list('role', flat=True)
        )
        self.assertEqual(roles, ['user', 'assistant'])

    def test_the_assistant_turn_is_marked_complete(self):
        self.client.post(
            self.url, data=json.dumps({'content': 'hi'}),
            content_type='application/json', **self.auth,
        )
        assistant = Message.objects.get(conversation=self.conversation, role='assistant')
        self.assertEqual(assistant.status, 'complete')
        self.assertIn('hi', assistant.content)
        self.assertIsNotNone(assistant.completed_at)

    def test_activity_and_count_move(self):
        before = self.conversation.last_message_at
        self.client.post(
            self.url, data=json.dumps({'content': 'hi'}),
            content_type='application/json', **self.auth,
        )
        self.conversation.refresh_from_db()
        self.assertGreater(self.conversation.last_message_at, before)
        self.assertEqual(self.conversation.message_count, 2)

    def test_an_empty_message_is_refused(self):
        response = self.client.post(
            self.url, data=json.dumps({'content': '   '}),
            content_type='application/json', **self.auth,
        )
        self.assertEqual(response.status_code, 400)

    def test_cannot_post_into_someone_elses_conversation(self):
        theirs = Conversation.objects.create(user_id=THEIR_ID)
        response = self.client.post(
            reverse('conversations:message-create', args=[theirs.id]),
            data=json.dumps({'content': 'hello'}),
            content_type='application/json', **self.auth,
        )
        self.assertEqual(response.status_code, 404)


@override_settings(LLM_PROVIDER='echo')
class StreamingTests(TransactionTestCase):
    """The SSE endpoint.

    ``TransactionTestCase`` and ``AsyncClient`` rather than the usual pair,
    because the view is a genuine async view: it reaches the database through
    ``sync_to_async``, which runs on a worker thread with its own connection,
    and that thread cannot see rows held inside a ``TestCase``'s uncommitted
    transaction. Slower, and the only way to exercise the real path.
    """

    def setUp(self):
        patcher = mock.patch('authentication.middleware.HRMAuthClient.validate_token')
        self.validate = patcher.start()
        self.addCleanup(patcher.stop)
        self.validate.return_value = dict(USER_DATA)

        # Every endpoint here is gated on the `nexora-ai` feature, which HRM
        # owns. These tests are about the chat API, not about the gate, so the
        # user holds it -- stated explicitly rather than left to a default, so
        # the gate being removed would not quietly stop being exercised.
        # tests/access/ is where the gate itself is tested.
        perm_patcher = mock.patch.object(
            HRMPermissionClient, 'has_feature', return_value=True
        )
        self.has_feature = perm_patcher.start()
        self.addCleanup(perm_patcher.stop)

        from agent.providers.registry import reset_instances
        reset_instances()
        self.addCleanup(reset_instances)

        self.async_client = AsyncClient()
        self.conversation = Conversation.objects.create(user_id=MY_ID)
        self.url = reverse('conversations:conversation-stream', args=[self.conversation.id])

    def stream(self, content='hello world'):
        async def run():
            response = await self.async_client.post(
                self.url, data=json.dumps({'content': content}),
                content_type='application/json',
                headers={'authorization': 'Bearer test-token'},
            )
            body = b''
            async for piece in response.streaming_content:
                body += piece
            return response, body.decode()

        return asyncio.run(run())

    def test_a_throttled_send_is_refused_with_a_time(self):
        """The ceiling on the view the browser actually uses.

        `ConversationStreamView` is a plain async Django view -- it has to be,
        for SSE under ASGI -- so DRF's throttle classes never ran on it, and
        the configured chat rate applied only to the scripted endpoint nobody
        calls. A single tab in a retry loop could spend a hosted quota that a
        colleague then finds missing.

        The refusal has to carry *when*: the two ceilings in front of the
        assistant clear in seconds and in hours respectively, and "try again
        later" does not tell those apart.
        """
        from django.core.cache import cache
        from django.test import override_settings

        cache.clear()
        self.addCleanup(cache.clear)

        rates = {'DEFAULT_THROTTLE_RATES': {'nexora_ai_chat': '2/min'}}
        with override_settings(REST_FRAMEWORK=rates):
            self.stream()
            self.stream()

            async def refused():
                return await self.async_client.post(
                    self.url, data=json.dumps({'content': 'again'}),
                    content_type='application/json',
                    headers={'authorization': 'Bearer test-token'},
                )

            response = asyncio.run(refused())

        self.assertEqual(response.status_code, 429)
        body = json.loads(response.content)
        self.assertGreater(body['retry_after'], 0)
        self.assertIn('try again in', body['error'])
        # The standard header too, so a client that knows nothing about this
        # service's response shape still backs off correctly.
        self.assertEqual(response['Retry-After'], str(body['retry_after']))

    def test_an_unthrottled_send_is_not_charged_for_a_refusal(self):
        """Refusing somebody must not also count against them, or a client
        that retries holds its own window full and locks itself out."""
        from django.core.cache import cache
        from django.test import override_settings

        cache.clear()
        self.addCleanup(cache.clear)

        with override_settings(
            REST_FRAMEWORK={'DEFAULT_THROTTLE_RATES': {'nexora_ai_chat': '1/min'}}
        ):
            self.stream()
            from conversations import throttling
            first = throttling.check(MY_ID)[1]
            throttling.check(MY_ID)
            throttling.check(MY_ID)
            self.assertLessEqual(throttling.check(MY_ID)[1], first)

    def test_response_is_an_event_stream(self):
        response, _ = self.stream()
        self.assertEqual(response['Content-Type'], 'text/event-stream')

    def test_proxy_buffering_is_disabled(self):
        # Without this nginx delivers the whole reply at the end, which turns a
        # streaming UI back into a spinner.
        response, _ = self.stream()
        self.assertEqual(response['X-Accel-Buffering'], 'no')

    def test_the_stream_reports_the_user_turn_first(self):
        # So the browser can reconcile its optimistic bubble before any of the
        # reply arrives.
        _, body = self.stream()
        self.assertTrue(body.startswith('event: user_message\n'))

    def test_the_stream_carries_start_deltas_and_done(self):
        _, body = self.stream()
        self.assertIn('event: start\n', body)
        self.assertIn('event: delta\n', body)
        self.assertIn('event: done\n', body)

    def test_deltas_arrive_in_pieces(self):
        _, body = self.stream()
        self.assertGreater(body.count('event: delta\n'), 1)

    def test_each_frame_has_json_on_a_single_line(self):
        # A raw newline inside the data field terminates the frame early and
        # the browser receives half an event.
        _, body = self.stream(content='line one\nline two')
        for frame in body.strip().split('\n\n'):
            data_line = [ln for ln in frame.split('\n') if ln.startswith('data: ')][0]
            json.loads(data_line[6:])

    def test_the_reply_is_persisted_after_streaming(self):
        self.stream(content='remember this')
        assistant = Message.objects.get(conversation=self.conversation, role='assistant')
        self.assertEqual(assistant.status, 'complete')
        self.assertIn('remember this', assistant.content)

    def test_an_unauthenticated_stream_is_refused(self):
        async def run():
            return await self.async_client.post(
                self.url, data=json.dumps({'content': 'hi'}),
                content_type='application/json',
            )
        self.assertEqual(asyncio.run(run()).status_code, 401)

    def test_cannot_stream_into_someone_elses_conversation(self):
        theirs = Conversation.objects.create(user_id=THEIR_ID)

        async def run():
            return await self.async_client.post(
                reverse('conversations:conversation-stream', args=[theirs.id]),
                data=json.dumps({'content': 'hi'}),
                content_type='application/json',
                headers={'authorization': 'Bearer test-token'},
            )
        self.assertEqual(asyncio.run(run()).status_code, 404)


class AttachmentTests(AuthenticatedAPITestCase):

    def setUp(self):
        super().setUp()
        self.conversation = Conversation.objects.create(user_id=MY_ID)
        self.url = reverse('conversations:attachment-upload')

    def upload(self, name='notes.txt', content=b'hello', content_type='text/plain'):
        from django.core.files.uploadedfile import SimpleUploadedFile
        upload = SimpleUploadedFile(name, content, content_type=content_type)
        return self.client.post(
            self.url,
            {'file': upload, 'conversation_id': str(self.conversation.id)},
            **self.auth,
        )

    def test_a_text_file_is_accepted(self):
        response = self.upload()
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()['original_name'], 'notes.txt')

    def test_an_unsupported_type_is_refused(self):
        response = self.upload(name='run.sh', content=b'#!/bin/sh', content_type='application/x-sh')
        self.assertEqual(response.status_code, 415)

    @override_settings(MAX_UPLOAD_BYTES=10)
    def test_an_oversized_file_is_refused(self):
        response = self.upload(content=b'x' * 100)
        self.assertEqual(response.status_code, 413)

    def test_cannot_upload_into_someone_elses_conversation(self):
        theirs = Conversation.objects.create(user_id=THEIR_ID)
        from django.core.files.uploadedfile import SimpleUploadedFile
        response = self.client.post(
            self.url,
            {
                'file': SimpleUploadedFile('a.txt', b'x', content_type='text/plain'),
                'conversation_id': str(theirs.id),
            },
            **self.auth,
        )
        self.assertEqual(response.status_code, 404)

    def test_the_browsers_filename_does_not_choose_the_storage_path(self):
        # Attacker-controlled text must not pick where a file lands.
        response = self.upload(name='../../../etc/passwd')
        self.assertEqual(response.status_code, 201)
        from conversations.models import Attachment
        attachment = Attachment.objects.get()
        self.assertNotIn('..', attachment.file.name)
        self.assertIn(str(attachment.id), attachment.file.name)

    # -- opening a file again ----------------------------------------------

    def _file_url(self, attachment_id):
        return reverse('conversations:attachment-file', args=[attachment_id])

    def _stored(self, **kwargs):
        from conversations.models import Attachment
        attachment = Attachment.objects.get(pk=self.upload(**kwargs).json()['id'])
        self.addCleanup(lambda: attachment.file.delete(save=False))
        return attachment

    def test_the_owner_gets_their_file_back(self):
        attachment = self._stored(name='lease.txt', content=b'Rent: 40,000.')

        response = self.client.get(self._file_url(attachment.id), **self.auth)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(b''.join(response.streaming_content), b'Rent: 40,000.')
        self.assertEqual(response['Content-Type'], 'text/plain')
        self.assertIn('lease.txt', response['Content-Disposition'])

    def test_a_file_is_never_served_for_the_browser_to_render(self):
        """Uploaded bytes, on an API origin: a download, and not sniffed."""
        attachment = self._stored()

        response = self.client.get(self._file_url(attachment.id), **self.auth)

        self.assertTrue(response['Content-Disposition'].startswith('attachment'))
        self.assertEqual(response['X-Content-Type-Options'], 'nosniff')

    def test_someone_elses_file_does_not_exist(self):
        attachment = self._stored()
        self.as_other_user()

        response = self.client.get(self._file_url(attachment.id), **self.auth)

        self.assertEqual(response.status_code, 404)

    def test_a_file_needs_a_signed_in_user(self):
        attachment = self._stored()

        response = self.client.get(self._file_url(attachment.id))

        self.assertIn(response.status_code, (401, 403))

    def test_a_row_whose_file_is_gone_says_so(self):
        attachment = self._stored()
        attachment.file.delete(save=False)

        response = self.client.get(self._file_url(attachment.id), **self.auth)

        self.assertEqual(response.status_code, 410)
