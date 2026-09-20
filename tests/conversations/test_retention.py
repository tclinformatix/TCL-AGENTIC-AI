"""What gets deleted, and what must survive.

Two rules, doing different jobs:

* ``purge_expired_conversations`` bounds the tables. Old is old, whoever owns
  it.
* ``purge_idle_conversations_over_cap`` bounds one *person's* history. It
  deletes only where both conditions hold -- their thread count is over the cap
  **and** the thread has been idle for months -- and it takes the longest-idle
  ones first.

The second rule is the one that can lose someone's work, so most of this file
is about the things it must refuse to touch: a thread from a light user, a
thread from this week, and any thread belonging to somebody else.
"""
from django.test import TestCase, override_settings
from django.utils import timezone

from conversations.models import Attachment, Conversation, Message
from conversations.tasks import (
    purge_expired_conversations,
    purge_idle_conversations_over_cap,
)

ASHA = '11111111-1111-4111-8111-111111111111'
RAKIB = '99999999-9999-4999-8999-999999999999'


def make(user_id, days_idle, title=''):
    """One conversation last used ``days_idle`` days ago."""
    when = timezone.now() - timezone.timedelta(days=days_idle)
    conversation = Conversation.objects.create(user_id=user_id, title=title)
    # Assigned after creation: ``last_message_at`` defaults to now, and a
    # default is not something ``create`` lets you backdate cleanly.
    Conversation.objects.filter(pk=conversation.pk).update(last_message_at=when)
    conversation.refresh_from_db()
    return conversation


def make_many(user_id, count, days_idle):
    return [make(user_id, days_idle + index) for index in range(count)]


def ids(user_id):
    return set(
        Conversation.objects.filter(user_id=user_id).values_list('id', flat=True)
    )


@override_settings(CONVERSATION_MAX_PER_USER=10, CONVERSATION_IDLE_DAYS=60)
class PerUserCapTests(TestCase):

    def test_a_user_under_the_cap_keeps_everything_however_old(self):
        # Age alone is not a reason. Someone with nine threads still opens the
        # one from two months ago -- that is what having nine threads means.
        make_many(ASHA, 9, days_idle=400)
        self.assertEqual(purge_idle_conversations_over_cap(), 0)
        self.assertEqual(Conversation.objects.filter(user_id=ASHA).count(), 9)

    def test_a_user_over_the_cap_keeps_everything_they_still_use(self):
        # Count alone is not a reason either. A busy fortnight is not a request
        # to delete a fortnight's work.
        make_many(ASHA, 30, days_idle=1)
        self.assertEqual(purge_idle_conversations_over_cap(), 0)
        self.assertEqual(Conversation.objects.filter(user_id=ASHA).count(), 30)

    def test_over_the_cap_and_idle_is_what_gets_deleted(self):
        make_many(ASHA, 15, days_idle=100)
        self.assertEqual(purge_idle_conversations_over_cap(), 5)
        self.assertEqual(Conversation.objects.filter(user_id=ASHA).count(), 10)

    def test_only_the_surplus_goes(self):
        # Not "everything idle". Five recent threads and ten idle ones on a cap
        # of ten is a surplus of five, so five go and five idle ones stay --
        # being old is not by itself a reason to delete something.
        make_many(ASHA, 5, days_idle=1)
        make_many(ASHA, 10, days_idle=200)
        self.assertEqual(purge_idle_conversations_over_cap(), 5)
        self.assertEqual(Conversation.objects.filter(user_id=ASHA).count(), 10)

    def test_the_cap_never_cuts_into_threads_still_in_use(self):
        # The cap is a target, not a guarantee. Someone with twelve threads
        # they used this week is over a cap of ten and stays over it: the sweep
        # has nothing it is allowed to take, and taking this week's work to hit
        # a number would be the worst possible trade.
        make_many(ASHA, 12, days_idle=1)
        make_many(ASHA, 3, days_idle=200)
        self.assertEqual(purge_idle_conversations_over_cap(), 3)
        self.assertEqual(Conversation.objects.filter(user_id=ASHA).count(), 12)

    def test_the_longest_idle_go_first(self):
        oldest = make(ASHA, days_idle=900, title='oldest')
        middle = make(ASHA, days_idle=300, title='middle')
        newest = make(ASHA, days_idle=90, title='newest')
        make_many(ASHA, 9, days_idle=1)

        purge_idle_conversations_over_cap()

        surviving = ids(ASHA)
        self.assertNotIn(oldest.id, surviving)
        self.assertNotIn(middle.id, surviving)
        self.assertIn(newest.id, surviving)

    def test_the_newest_are_kept_whatever_their_age(self):
        # Everything this person has is ancient, and they are over the cap.
        # They still keep exactly the cap, and it is the ten most recent.
        conversations = make_many(ASHA, 14, days_idle=300)
        purge_idle_conversations_over_cap()

        surviving = ids(ASHA)
        self.assertEqual(len(surviving), 10)
        # make_many walks days_idle upward, so the first ten are the newest.
        for kept in conversations[:10]:
            self.assertIn(kept.id, surviving)
        for gone in conversations[10:]:
            self.assertNotIn(gone.id, surviving)

    def test_a_rename_does_not_rescue_a_thread(self):
        # "Idle" is last_message_at, which only a real turn moves -- not
        # updated_at, which a rename or an archive touches. The question is
        # whether the conversation is still used, not whether it was tidied.
        renamed = make(ASHA, days_idle=400)
        renamed.title = 'Important, do not delete'
        renamed.title_source = Conversation.TitleSource.USER
        renamed.save()
        make_many(ASHA, 12, days_idle=1)

        purge_idle_conversations_over_cap()
        self.assertNotIn(renamed.id, ids(ASHA))

    def test_one_persons_hoarding_does_not_touch_anyone_else(self):
        make_many(ASHA, 20, days_idle=300)
        rakib = make_many(RAKIB, 5, days_idle=300)

        purge_idle_conversations_over_cap()

        self.assertEqual(Conversation.objects.filter(user_id=ASHA).count(), 10)
        self.assertEqual(ids(RAKIB), {row.id for row in rakib})

    def test_archived_threads_count_and_are_eligible(self):
        # Archiving is how the sidebar is cleared; it is not a promise to keep
        # something forever, and an archived thread that nobody has opened in
        # months is the clearest possible candidate.
        archived = make(ASHA, days_idle=400)
        archived.status = Conversation.Status.ARCHIVED
        archived.save(update_fields=['status'])
        make_many(ASHA, 12, days_idle=1)

        purge_idle_conversations_over_cap()
        self.assertNotIn(archived.id, ids(ASHA))

    def test_the_transcript_goes_with_the_thread(self):
        doomed = make_many(ASHA, 12, days_idle=300)
        Message.objects.create(
            conversation=doomed[-1], role='user', content='hello',
        )
        purge_idle_conversations_over_cap()
        self.assertEqual(Message.objects.count(), 0)

    def test_nothing_to_do_is_cheap_and_quiet(self):
        self.assertEqual(purge_idle_conversations_over_cap(), 0)

    @override_settings(CONVERSATION_MAX_PER_USER=0)
    def test_a_cap_of_zero_disables_the_rule_rather_than_deleting_everything(self):
        # The reading that loses every conversation in the product is available
        # from a mistyped environment variable, so it is refused explicitly.
        make_many(ASHA, 5, days_idle=900)
        self.assertEqual(purge_idle_conversations_over_cap(), 0)
        self.assertEqual(Conversation.objects.filter(user_id=ASHA).count(), 5)


class AbsoluteRetentionTests(TestCase):

    @override_settings(CONVERSATION_RETENTION_DAYS=180)
    def test_anything_past_the_window_goes_regardless_of_count(self):
        ancient = make(ASHA, days_idle=400)
        recent = make(ASHA, days_idle=5)
        self.assertEqual(purge_expired_conversations(), 1)
        self.assertEqual(ids(ASHA), {recent.id})
        self.assertFalse(Conversation.objects.filter(pk=ancient.pk).exists())


@override_settings(CONVERSATION_MAX_PER_USER=1, CONVERSATION_IDLE_DAYS=60)
class AttachmentCleanupTests(TestCase):
    """Deleting the rows is not deleting the data."""

    def test_uploaded_files_are_removed_from_disk_too(self):
        from django.core.files.base import ContentFile

        doomed = make(ASHA, days_idle=300)
        make_many(ASHA, 2, days_idle=1)

        attachment = Attachment.objects.create(
            conversation=doomed,
            uploaded_by_id=ASHA,
            original_name='payslip.txt',
            content_type='text/plain',
            size_bytes=5,
        )
        attachment.file.save('payslip.txt', ContentFile(b'hello'), save=True)
        storage, name = attachment.file.storage, attachment.file.name
        self.assertTrue(storage.exists(name))

        purge_idle_conversations_over_cap()

        # A FileField row disappearing leaves its bytes behind forever.
        # Retention that frees rows while the attachment directory grows is
        # retention that does not work.
        self.assertFalse(Conversation.objects.filter(pk=doomed.pk).exists())
        self.assertFalse(storage.exists(name))
