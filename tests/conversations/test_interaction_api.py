"""The endpoint a click arrives at.

The only route in this service by which a record anywhere in Nexora can change,
so the tests are about who may reach it and what a request to it can express --
not about leave, which is tested against the handlers in
``tests/agent/test_leave_tools.py``.

The properties asserted here:

* Only the owner can answer their own card, and somebody else's is **404**, not
  403. A 403 confirms the id exists.
* The card's action is not in anything that crosses the wire, in either
  direction.
* The same click arriving twice writes once.
* A completed write is recorded before the reply is narrated, so a reader who
  disappears mid-stream loses a sentence and not the record of what they did.
"""
import json
from unittest import mock

from django.urls import reverse
from django.utils import timezone

from agent.tools.confirmed import Outcome
from agent.tools.results import ok
from conversations.models import Conversation, PendingInteraction

from .test_api import MY_ID, THEIR_ID, AuthenticatedAPITestCase


def a_payload():
    return {
        'kind': 'confirm',
        'title': 'Submit this leave request?',
        'options': [
            {'id': 'submit', 'label': 'Submit', 'variant': 'primary'},
            {'id': 'decline', 'label': 'Not now', 'variant': 'neutral'},
        ],
    }


class InteractionAccessTests(AuthenticatedAPITestCase):
    """Who may answer a card."""

    def setUp(self):
        super().setUp()
        self.conversation = Conversation.objects.create(
            user_id=MY_ID, company_reference_id=4,
        )
        self.interaction = PendingInteraction.objects.create(
            conversation=self.conversation,
            user_id=MY_ID,
            kind='confirm',
            payload=a_payload(),
            tool_name='apply_for_leave',
            arguments={'leave_policy_id': '7'},
            expires_at=timezone.now() + timezone.timedelta(minutes=30),
        )

    def _url(self, conversation=None, interaction=None):
        return reverse('conversations:interaction-respond', args=[
            (conversation or self.conversation).id,
            (interaction or self.interaction).id,
        ])

    def _post(self, body=None, **extra):
        return self.client.post(
            self._url(),
            data=json.dumps(body if body is not None else {'option_id': 'decline'}),
            content_type='application/json',
            **{**self.auth, **extra},
        )

    def test_declining_settles_the_card_without_running_anything(self):
        response = self._post()
        self.assertEqual(response.status_code, 200)
        self.interaction.refresh_from_db()
        self.assertEqual(self.interaction.status,
                         PendingInteraction.Status.CANCELLED)

    def test_a_long_option_id_does_not_overflow_the_key(self):
        """`cancel_request`, `approve_selected` and a BOQ line code are all
        longer than `decline`. The browser used to build the key from the card
        id, the option id and a timestamp, which passed 64 characters for
        those and was refused -- shown to the user as "(400)"."""
        key = f'{self.interaction.id}-approve_selected-1759300000000'
        self.assertGreater(len(key), 64)
        response = self._post({'option_id': 'decline', 'idempotency_key': key})
        self.assertEqual(response.status_code, 200)

    def test_an_unreadable_response_says_why_under_error(self):
        """The browser reads one key. A bare field dict reached the user as a
        status code."""
        response = self._post({'option_id': 'decline',
                               'idempotency_key': 'k' * 200})
        self.assertEqual(response.status_code, 400)
        body = response.json()
        self.assertIn('error', body)
        self.assertIsInstance(body['error'], str)
        self.assertIn('idempotency key', body['error'])

    def test_another_users_card_is_not_found(self):
        """Not merely refused. A 403 would confirm the id exists."""
        theirs = PendingInteraction.objects.create(
            conversation=Conversation.objects.create(user_id=THEIR_ID),
            user_id=THEIR_ID,
            kind='confirm',
            payload=a_payload(),
            tool_name='apply_for_leave',
            arguments={},
            expires_at=timezone.now() + timezone.timedelta(minutes=30),
        )
        response = self.client.post(
            reverse('conversations:interaction-respond',
                    args=[theirs.conversation_id, theirs.id]),
            data=json.dumps({'option_id': 'decline'}),
            content_type='application/json',
            **self.auth,
        )
        self.assertEqual(response.status_code, 404)

    def test_a_card_from_another_conversation_is_not_found(self):
        """The id pair must agree. Otherwise a card is reachable through any
        conversation the caller happens to own."""
        other = Conversation.objects.create(user_id=MY_ID)
        response = self.client.post(
            self._url(conversation=other),
            data=json.dumps({'option_id': 'decline'}),
            content_type='application/json',
            **self.auth,
        )
        self.assertEqual(response.status_code, 404)

    def test_an_unauthenticated_click_is_refused(self):
        response = self.client.post(
            self._url(),
            data=json.dumps({'option_id': 'decline'}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 401)

    def test_an_option_that_was_not_offered_is_a_400_and_leaves_the_card_open(self):
        """So the user can still answer it properly."""
        response = self._post({'option_id': 'approve_everything'})
        self.assertEqual(response.status_code, 400)
        self.interaction.refresh_from_db()
        self.assertEqual(self.interaction.status,
                         PendingInteraction.Status.PENDING)

    def test_malformed_json_is_a_400(self):
        response = self.client.post(
            self._url(), data='{not json', content_type='application/json',
            **self.auth,
        )
        self.assertEqual(response.status_code, 400)


class IdempotencyTests(AuthenticatedAPITestCase):
    """The same click, twice."""

    def setUp(self):
        super().setUp()
        self.conversation = Conversation.objects.create(user_id=MY_ID)
        self.interaction = PendingInteraction.objects.create(
            conversation=self.conversation,
            user_id=MY_ID,
            kind='confirm',
            payload=a_payload(),
            tool_name='apply_for_leave',
            arguments={},
            expires_at=timezone.now() + timezone.timedelta(minutes=30),
        )
        self.url = reverse('conversations:interaction-respond',
                           args=[self.conversation.id, self.interaction.id])

    def _click(self, key='k-1'):
        return self.client.post(
            self.url,
            data=json.dumps({'option_id': 'decline', 'idempotency_key': key}),
            content_type='application/json',
            **self.auth,
        )

    def test_a_replayed_key_is_answered_from_the_row(self):
        """A double tap, a retry after a dropped connection, a refresh
        mid-write. The second one must not act."""
        self._click()
        self.interaction.refresh_from_db()
        first_answered_at = self.interaction.answered_at

        second = self._click()

        self.assertEqual(second.status_code, 200)
        self.assertTrue(second.json().get('replayed'))
        self.interaction.refresh_from_db()
        self.assertEqual(self.interaction.answered_at, first_answered_at)

    def test_the_key_is_recorded_on_the_row(self):
        self._click('k-abc')
        self.interaction.refresh_from_db()
        self.assertEqual(self.interaction.idempotency_key, 'k-abc')


class WireShapeTests(AuthenticatedAPITestCase):
    """What crosses, in both directions."""

    def setUp(self):
        super().setUp()
        self.conversation = Conversation.objects.create(user_id=MY_ID)
        self.interaction = PendingInteraction.objects.create(
            conversation=self.conversation,
            user_id=MY_ID,
            kind='confirm',
            payload=a_payload(),
            tool_name='apply_leave_for_employee',
            arguments={'employee_id_ref': 'TCL99999', 'leave_policy_id': '7'},
            expires_at=timezone.now() + timezone.timedelta(minutes=30),
        )

    def test_a_thread_never_ships_the_action_to_the_browser(self):
        """The security property, at the serializer.

        `tool_name` and `arguments` are the half that must not cross. If they
        ever appear here, a client can read what a button would do -- and the
        step after that is a client that expects to change it.
        """
        response = self.client.get(
            reverse('conversations:conversation-detail',
                    args=[self.conversation.id]),
            **self.auth,
        )
        body = json.dumps(response.json())

        self.assertNotIn('apply_leave_for_employee', body)
        self.assertNotIn('TCL99999', body)

    def test_a_thread_does_ship_the_card_and_its_state(self):
        """A reopened thread has to show the card, and show it settled if it
        is. A stale "waiting for you" on something already done is how somebody
        approves the same leave twice."""
        from conversations.models import Message

        message = Message.objects.create(
            conversation=self.conversation, role='assistant', content='Confirm?',
        )
        self.interaction.message = message
        self.interaction.save(update_fields=['message'])

        response = self.client.get(
            reverse('conversations:conversation-detail',
                    args=[self.conversation.id]),
            **self.auth,
        )
        rows = [
            row for row in response.json()['messages']
            if row['id'] == str(message.id)
        ]
        self.assertEqual(len(rows), 1)
        card = rows[0]['interactions'][0]
        self.assertEqual(card['status'], 'pending')
        self.assertTrue(card['is_open'])
        self.assertEqual(card['payload']['title'], 'Submit this leave request?')


class SettledCardHonestyTests(AuthenticatedAPITestCase):
    """What a card says about itself after it has been answered.

    `status` cannot answer this. A write HRM refused settles as `answered`
    exactly like one that succeeded -- deliberately, because a failed write
    must not invite a second click on a call that may in fact have landed. So
    the browser had nothing to distinguish them by, and rendered a grey tick
    and the word "Confirmed." over a leave request that was never created,
    directly above the assistant saying it had not worked.
    """

    def setUp(self):
        super().setUp()
        self.conversation = Conversation.objects.create(user_id=MY_ID)

    def _card(self, **kwargs):
        return PendingInteraction.objects.create(
            conversation=self.conversation,
            user_id=MY_ID,
            kind='confirm',
            payload=a_payload(),
            tool_name='apply_for_leave',
            arguments={},
            expires_at=timezone.now() + timezone.timedelta(minutes=30),
            **kwargs,
        )

    def test_a_refused_write_does_not_read_as_confirmed(self):
        card = self._card(
            status=PendingInteraction.Status.ANSWERED,
            result={'status': 'refused', 'mutating': True},
        )
        self.assertEqual(card.outcome, 'failed')

    def test_a_completed_write_reads_as_done(self):
        card = self._card(
            status=PendingInteraction.Status.ANSWERED,
            result={'status': 'ok', 'mutating': True},
        )
        self.assertEqual(card.outcome, 'done')

    def test_answering_a_card_that_asked_the_next_question_claims_nothing(self):
        """A CHOICE card is answered and nothing ran. Neither "Confirmed." nor
        "did not go through" is true of it."""
        card = self._card(status=PendingInteraction.Status.ANSWERED, result=None)
        self.assertEqual(card.outcome, 'answered')

    def test_declining_and_expiring_keep_their_own_words(self):
        self.assertEqual(
            self._card(status=PendingInteraction.Status.CANCELLED).outcome,
            'declined',
        )
        self.assertEqual(
            self._card(status=PendingInteraction.Status.EXPIRED).outcome,
            'expired',
        )

    def test_an_open_card_has_no_outcome_yet(self):
        self.assertEqual(self._card().outcome, '')

    def test_a_reopened_thread_carries_the_outcome_but_not_the_result(self):
        """The whole point of a derived field. `result` holds HRM's own text
        and the arguments the call was made with, and must not cross; the
        verdict must."""
        from conversations.models import Message

        message = Message.objects.create(
            conversation=self.conversation, role='assistant', content='Confirm?',
        )
        card = self._card(
            message=message,
            status=PendingInteraction.Status.ANSWERED,
            result={'status': 'refused', 'text': 'Leave Policy no longer active'},
        )

        response = self.client.get(
            reverse('conversations:conversation-detail',
                    args=[self.conversation.id]),
            **self.auth,
        )
        body = response.json()
        row = next(r for r in body['messages'] if r['id'] == str(message.id))
        self.assertEqual(row['interactions'][0]['outcome'], 'failed')
        self.assertNotIn('Leave Policy no longer active', json.dumps(body))
        self.assertEqual(str(card.id), row['interactions'][0]['id'])


class OrderingTests(AuthenticatedAPITestCase):
    """The write is recorded before the reply is narrated."""

    def setUp(self):
        super().setUp()
        self.conversation = Conversation.objects.create(user_id=MY_ID)
        self.interaction = PendingInteraction.objects.create(
            conversation=self.conversation,
            user_id=MY_ID,
            kind='confirm',
            payload=a_payload(),
            tool_name='apply_for_leave',
            arguments={},
            expires_at=timezone.now() + timezone.timedelta(minutes=30),
        )

    def test_a_settled_card_stays_settled_if_the_reader_disappears(self):
        """The ordering that makes a dropped connection survivable.

        If narration came first, a reader who went away mid-stream would leave
        the card live -- and it would come back, inviting a second click on
        something that already happened.
        """
        written = ok('Leave request submitted.')
        written.mutating = True
        outcome = Outcome(
            PendingInteraction.Status.ANSWERED,
            result=written,
            message='Submitted.',
            interaction=self.interaction,
            option_id='submit',
        )

        with mock.patch('conversations.views.execute_confirmed',
                        return_value=outcome):
            self.client.post(
                reverse('conversations:interaction-respond',
                        args=[self.conversation.id, self.interaction.id]),
                data=json.dumps({'option_id': 'submit'}),
                content_type='application/json',
                **self.auth,
            )

        # Settled already, without a single byte of the reply having been
        # generated -- the streaming body is a generator nothing has pulled on
        # yet. That is the ordering: a reader who never reads still leaves the
        # action recorded.
        self.interaction.refresh_from_db()
        self.assertEqual(self.interaction.status,
                         PendingInteraction.Status.ANSWERED)
        self.assertEqual(self.interaction.result['status'], 'ok')
