"""A file is still there on the next message.

What a user was told: "I can explain the PDF, but it has not come through in
this chat. Please attach it here." -- one message after attaching it. Three
separate causes, each pinned here:

* the file was visible only on the turn it arrived with;
* a file whose extraction had not run yet (or never would: no worker on the
  queue) was left out of the prompt entirely;
* a scan, which has no text layer, extracted to a few stray characters and was
  then left out for having nothing in it.
"""
from unittest import mock

from asgiref.sync import async_to_sync
from django.core.files.base import ContentFile
from django.test import TestCase, override_settings

from agent.runtime import AgentRuntime
from agent.tools.catalog import documents
from agent.tools.registry import ToolContext, get_tool
from agent.tools.results import Status
from conversations import tasks
from conversations.models import Attachment, Conversation, Message

OWNER_ID = 7


class AttachmentTestCase(TestCase):

    def setUp(self):
        self.conversation = Conversation.objects.create(user_id=OWNER_ID)

    def _message(self, content='hello'):
        return Message.objects.create(
            conversation=self.conversation, role='user', content=content,
            status='complete',
        )

    def _file(self, message, name='notes.txt', body=b'Clause 4: ten days.',
              content_type='text/plain', status='pending', text=''):
        attachment = Attachment(
            conversation=self.conversation, message=message,
            uploaded_by_id=OWNER_ID, original_name=name,
            content_type=content_type, size_bytes=len(body),
            extraction_status=status, extracted_text=text,
        )
        attachment.file.save(name, ContentFile(body), save=True)
        self.addCleanup(lambda: attachment.file.delete(save=False))
        return attachment

    def _load(self, message):
        runtime = AgentRuntime(conversation=self.conversation, user=None,
                               user_token=None)
        return async_to_sync(runtime._load_attachments)(message)


class LoadingTests(AttachmentTestCase):

    def test_an_earlier_messages_file_is_loaded_on_a_later_turn(self):
        first = self._message('here is the policy')
        self._file(first, status='done', text='Clause 4: ten days.')
        second = self._message('explain it')

        loaded = self._load(second)

        self.assertEqual([a.original_name for a in loaded], ['notes.txt'])
        self.assertTrue(loaded[0].earlier)

    def test_this_messages_file_is_first_and_not_marked_earlier(self):
        first = self._message()
        self._file(first, name='old.txt', status='done', text='old')
        second = self._message()
        self._file(second, name='new.txt', status='done', text='new')

        loaded = self._load(second)

        self.assertEqual([a.original_name for a in loaded], ['new.txt', 'old.txt'])
        self.assertEqual([a.earlier for a in loaded], [False, True])

    def test_a_pending_file_is_read_before_the_turn_runs(self):
        """No worker picked it up -- the state five of ten dev uploads were in."""
        message = self._message('explain this')
        self._file(message, status='pending')

        loaded = self._load(message)

        self.assertEqual(loaded[0].extraction_status, 'done')
        self.assertEqual(loaded[0].extracted_text, 'Clause 4: ten days.')

    def test_an_unbound_upload_is_not_part_of_the_conversation_yet(self):
        message = self._message()
        self._file(None, name='not-sent.txt', status='done', text='draft')
        self.assertEqual(self._load(message), [])

    def test_another_conversations_file_is_never_loaded(self):
        other = Conversation.objects.create(user_id=OWNER_ID)
        theirs = Message.objects.create(conversation=other, role='user',
                                        content='x', status='complete')
        Attachment.objects.create(
            conversation=other, message=theirs, uploaded_by_id=OWNER_ID,
            original_name='secret.txt', content_type='text/plain', size_bytes=1,
            extraction_status='done', extracted_text='secret',
        )
        self.assertEqual(self._load(self._message()), [])


class ScanTests(AttachmentTestCase):

    def test_a_pdf_with_no_text_layer_is_treated_as_a_scan(self):
        self.assertTrue(tasks._is_scan('  \n 3 '))
        self.assertFalse(tasks._is_scan('This agreement is made on the first day of'))

    @override_settings(NEXORA_AI_ATTACHMENT_VISION='on')
    def test_a_scanned_pdf_is_transcribed_instead_of_recorded_as_empty(self):
        attachment = self._file(self._message(), name='scan.pdf', body=b'%PDF-',
                                content_type='application/pdf')
        with mock.patch.object(tasks, '_extract_pdf', return_value=' 3 '), \
                mock.patch.object(tasks, '_transcribe_pdf',
                                  return_value='[Page 1]\nCasual Leave Form') as read:
            tasks.extract_attachment_text.run(str(attachment.pk))

        attachment.refresh_from_db()
        read.assert_called_once()
        self.assertEqual(attachment.extraction_status, 'done')
        self.assertIn('Casual Leave Form', attachment.extracted_text)

    @override_settings(NEXORA_AI_ATTACHMENT_VISION='on')
    def test_a_pdf_with_text_is_not_sent_to_the_vision_model(self):
        attachment = self._file(self._message(), name='typed.pdf', body=b'%PDF-',
                                content_type='application/pdf')
        with mock.patch.object(tasks, '_extract_pdf', return_value='A' * 200), \
                mock.patch.object(tasks, '_transcribe_pdf') as read:
            tasks.extract_attachment_text.run(str(attachment.pk))
        read.assert_not_called()

    @override_settings(NEXORA_AI_ATTACHMENT_VISION='on')
    def test_an_image_is_read_rather_than_skipped(self):
        attachment = self._file(self._message(), name='photo.jpg', body=b'\xff\xd8',
                                content_type='image/jpeg')
        with mock.patch.object(tasks, '_transcribe', return_value='Site memo') as read:
            tasks.extract_attachment_text.run(str(attachment.pk))
        attachment.refresh_from_db()
        self.assertEqual(read.call_args.kwargs.get('mime'), 'image/jpeg')
        self.assertEqual(attachment.extracted_text, 'Site memo')

    @override_settings(NEXORA_AI_ATTACHMENT_VISION='off')
    def test_with_vision_off_an_image_is_skipped_as_before(self):
        attachment = self._file(self._message(), name='photo.jpg', body=b'\xff\xd8',
                                content_type='image/jpeg')
        tasks.extract_attachment_text.run(str(attachment.pk))
        attachment.refresh_from_db()
        self.assertEqual(attachment.extraction_status, 'skipped')


class ReadAttachmentToolTests(AttachmentTestCase):

    def _context(self, conversation=None):
        return ToolContext(user=None, user_token='t',
                           conversation_id=str((conversation or self.conversation).id))

    def test_it_reads_the_most_recent_file(self):
        self._file(self._message(), status='done', text='Clause 4: ten days.')
        result = documents.read_attachment({}, self._context())
        self.assertEqual(result.status, Status.OK)
        self.assertIn('Clause 4: ten days.', result.text)

    def test_it_finds_a_file_by_part_of_its_name(self):
        message = self._message()
        self._file(message, name='leave_policy.txt', status='done', text='POLICY')
        self._file(message, name='boq.txt', status='done', text='BOQ')
        result = documents.read_attachment({'name': 'policy'}, self._context())
        self.assertIn('POLICY', result.text)
        self.assertNotIn('BOQ', result.text)

    def test_a_wrong_name_lists_what_there_is(self):
        self._file(self._message(), name='boq.txt', status='done', text='BOQ')
        result = documents.read_attachment({'name': 'payslip'}, self._context())
        self.assertEqual(result.status, Status.INVALID)
        self.assertIn('boq.txt', result.text)

    def test_an_unreadable_file_is_received_not_missing(self):
        self._file(self._message(), name='scan.pdf', status='done', text='',
                   content_type='application/pdf')
        result = documents.read_attachment({}, self._context())
        self.assertEqual(result.status, Status.EMPTY)
        self.assertIn('was received', result.text)

    def test_a_long_file_is_read_in_pieces(self):
        self._file(self._message(), status='done',
                   text='A' * documents.READ_LIMIT + 'TAIL')
        first = documents.read_attachment({}, self._context())
        self.assertIn('call again with start=', first.text)
        second = documents.read_attachment({'start': documents.READ_LIMIT},
                                           self._context())
        self.assertIn('TAIL', second.text)

    def test_another_conversations_file_cannot_be_reached(self):
        self._file(self._message(), name='mine.txt', status='done', text='MINE')
        other = Conversation.objects.create(user_id=OWNER_ID + 1)
        result = documents.read_attachment({'name': 'mine'}, self._context(other))
        self.assertEqual(result.status, Status.EMPTY)

    def test_it_is_not_a_permission_anyone_holds(self):
        """Offered by the loop when the conversation has a file, never listed
        as a capability -- so a user with no permissions is still told so."""
        self.assertTrue(get_tool('read_attachment').meta)


class AnyDocumentTests(AttachmentTestCase):
    """A file is something to talk about, not only something to import.

    People attach contracts, policies, letters and reports and ask about
    them. Two things used to get in the way: only the first 20,000 characters
    of a document were ever kept, so nothing past them could be answered, and
    every word that describes a file ("this pdf", "read the attached") was a
    trigger for the BOQ importer.
    """

    def test_the_whole_document_is_kept_not_just_what_one_prompt_holds(self):
        body = ('Clause. ' * 10000).encode()          # 80,000 characters
        attachment = self._file(self._message(), name='contract.txt', body=body)

        with override_settings(MAX_EXTRACTED_TEXT_CHARS=20000):
            tasks.extract_attachment_text.run(str(attachment.pk))

        attachment.refresh_from_db()
        self.assertGreater(len(attachment.extracted_text), 70000)

    @override_settings(MAX_STORED_ATTACHMENT_CHARS=500)
    def test_what_is_kept_is_still_bounded(self):
        attachment = self._file(self._message(), name='huge.txt', body=b'x' * 5000)

        tasks.extract_attachment_text.run(str(attachment.pk))

        attachment.refresh_from_db()
        self.assertEqual(len(attachment.extracted_text), 500)

    def test_the_end_of_a_long_document_can_be_reached(self):
        text = 'a' * 30000 + ' Termination: ninety days notice.'
        self._file(self._message(), name='contract.txt', status='done', text=text)
        context = ToolContext(user=None, user_token=None,
                              conversation_id=self.conversation.pk)

        result = documents.read_attachment({'start': 20000}, context)

        self.assertIn('ninety days notice', result.text)

    def test_words_about_files_do_not_point_at_the_boq_importer(self):
        spec = get_tool('import_boq_document')
        about_files = {'file', 'pdf', 'document', 'attached', 'read', 'excel', 'scan'}

        self.assertFalse(about_files & set(spec.triggers))
        self.assertFalse([p for p in spec.phrases if 'boq' not in p and 'bill' not in p])
        self.assertIn('ONLY when the user asks to import', spec.description)

    @override_settings(MAX_EXTRACTED_TEXT_CHARS=50, MAX_STORED_ATTACHMENT_CHARS=5000)
    def test_a_file_cut_at_the_old_bound_is_read_again(self):
        """Rows stored before the whole text was kept, and anything read by a
        worker still on the old code, heal on the next turn that uses them."""
        body = b'a' * 300 + b' Termination: ninety days.'
        attachment = self._file(self._message(), name='contract.txt', body=body,
                                status='done', text='a' * 50)

        tasks.ensure_extracted(attachment)

        self.assertIn('ninety days', attachment.extracted_text)

    @override_settings(MAX_STORED_ATTACHMENT_CHARS=100)
    def test_the_end_of_what_was_kept_is_not_called_the_end_of_the_file(self):
        self._file(self._message(), name='huge.txt', status='done', text='x' * 100)
        context = ToolContext(user=None, user_token=None,
                              conversation_id=self.conversation.pk)

        result = documents.read_attachment({}, context)

        self.assertIn('longer than what could be kept', result.text)
