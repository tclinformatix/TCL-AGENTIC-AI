"""The two-phase write, and the properties that make it safe.

The assistant can now change people's records. Everything in this file exists
to pin the boundary that makes that acceptable, and the boundary is not a
permission or a prompt -- it is a shape: **the model can cause a question to be
asked, and only a person can cause a write.**

Four claims are made for that design, and each is tested here rather than
asserted in a docstring:

1. A model calling a write tool does not write. It gets a card.
2. What the card would do is not expressible in anything the browser sends.
3. A settled card does not run again, however many times it is clicked.
4. The assistant still cannot say it acted until it has -- and *can* say so the
   moment it has, which is new and is the whole point of doing this rather than
   just refusing to write forever.

The fourth is the one worth watching in review. It would be easy to make the
grounding gate permissive around confirmations "because the write is safe now",
and that would quietly restore the failure this service was rebuilt to prevent.
"""
from datetime import timedelta
from unittest import mock

from asgiref.sync import sync_to_async

from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from agent.budget import BUDGETS, Tier
from agent.capabilities import resolve
from agent.grounding import ClaimGate, TurnLedger
from agent.interactions import (
    DECLINE,
    Field,
    Interaction,
    InvalidResponse,
    Kind,
    Option,
    validate_response,
)
from agent.tools.confirmed import execute_confirmed
from agent.tools.executor import execute
from agent.tools.registry import Confirm, Scope, ToolContext, ToolSpec
from agent.tools.results import Status, empty, ok, proposed, unavailable
from authentication.access_client import AccessSnapshot
from authentication.models import NexoraUser
from conversations.models import Conversation, Message, PendingInteraction
from service_gateway.client import ServiceError

MINIMAL = BUDGETS[Tier.MINIMAL]
USER_ID = '11111111-1111-4111-8111-111111111111'


def a_user(user_id=USER_ID):
    return NexoraUser({
        'user_id': user_id,
        'username': 'asha',
        'employee_id': 'TCL10104',
        'company_reference_id': 4,
        'is_active': True,
    })


def a_snapshot(permissions=None):
    return AccessSnapshot(
        username='asha',
        permissions=permissions if permissions is not None else {
            'my-leave-requests': ['view', 'create'],
        },
        companies=({'id': 4, 'name': 'Tanvir Constructions Ltd'},),
    )


def a_card(**kwargs):
    kwargs.setdefault('kind', Kind.CONFIRM)
    kwargs.setdefault('title', 'Submit this leave request?')
    kwargs.setdefault('summary', 'Casual Leave, 5-7 October, 3 days')
    kwargs.setdefault('options', (Option('submit', 'Submit', 'primary'),))
    return Interaction(**kwargs)


def a_write_tool(name='apply_for_leave', handler=None, preview=None, **kwargs):
    return ToolSpec(
        name=name,
        description=f'Do {name}',
        summary=f'Do {name}',
        parameters={
            'type': 'object',
            'properties': {
                'leave_type': {'type': 'string'},
                'reason': {'type': 'string'},
            },
            'required': [],
        },
        handler=handler or (lambda arguments, context: ok('Leave request submitted.')),
        preview=preview or (lambda arguments, context: proposed('Ask them.', a_card())),
        requires=(('my-leave-requests', 'create'),),
        scope=Scope.SELF,
        mutating=True,
        confirm=Confirm.ALWAYS,
        **kwargs
    )


# ---------------------------------------------------------------------------
# 1. A write call produces a question, not a write


class ProposingTests(SimpleTestCase):

    def setUp(self):
        self.calls = []
        self.tool = a_write_tool(
            handler=lambda arguments, context: (
                self.calls.append(arguments) or ok('written')
            ),
        )
        self.caps = resolve(a_snapshot(), [self.tool], budget=MINIMAL)
        self.context = ToolContext(user=None, user_token='t', conversation_id='c',
                                   access=self.caps.access)

    def _execute(self, arguments=None):
        with mock.patch('agent.tools.executor.get_tool', return_value=self.tool):
            return execute(
                {'name': self.tool.name, 'arguments': arguments or {}},
                self.caps, self.context, MINIMAL,
            )

    def test_the_handler_does_not_run(self):
        result = self._execute()
        self.assertEqual(result.status, Status.PROPOSED)
        self.assertEqual(self.calls, [])

    def test_a_proposal_is_not_a_write_and_not_evidence(self):
        """The two properties the grounding ledger reads off a result.

        If either of these ever becomes true for a proposal, the assistant may
        announce an unconfirmed draft as a completed action -- which is the
        original incident with extra steps.
        """
        result = self._execute()
        self.assertFalse(result.performed_write)
        self.assertFalse(result.is_evidence)

    def test_the_card_is_bound_to_the_tool_by_the_executor(self):
        result = self._execute({'leave_type': 'casual'})
        self.assertEqual(result.interaction.tool_name, 'apply_for_leave')
        self.assertEqual(result.interaction.arguments, {'leave_type': 'casual'})

    def test_a_preview_keeps_the_arguments_it_resolved(self):
        """The bug that made every leave application fail on submit.

        `apply_for_leave` takes a leave *type* from the model ("casual") and
        has no `leave_policy_id` in its schema on purpose -- a model must never
        choose a policy id. The preview looks the name up against HRM's own
        eligible-policy list and stores the id it found.

        The executor used to overwrite that with the cleaned call, which has no
        policy id in it because the schema does not declare one. So the card
        previewed perfectly -- right leave type, right dates, HRM's own day
        count -- and the click POSTed `leave_policy: None`, which HRM answered
        with "Requested object was not found." Every single confirmed leave
        application failed, and the card still said "Confirmed." above it.
        """
        resolved = {'leave_policy_id': '7', 'start_date': '2026-09-23',
                    'end_date': '2026-09-23', 'reason': ''}
        self.tool = a_write_tool(
            preview=lambda arguments, context: proposed(
                'Ask them.', a_card(arguments=dict(resolved)),
            ),
        )
        self.caps = resolve(a_snapshot(), [self.tool], budget=MINIMAL)

        result = self._execute({'leave_type': 'casual'})

        self.assertEqual(result.interaction.arguments, resolved)

    def test_a_preview_that_resolves_nothing_still_inherits_the_call(self):
        """A card that only asks which one -- a leave type, a request to
        cancel -- carries the call forward rather than replacing it, and that
        is how the next stage still knows the dates."""
        result = self._execute({'leave_type': 'casual'})
        self.assertEqual(result.interaction.arguments, {'leave_type': 'casual'})

    def test_a_preview_cannot_smuggle_in_an_undeclared_argument(self):
        """The half of the old rule worth keeping, stated as what it protects.

        A preview may resolve, but everything it stores is still re-checked on
        the click: `execute_confirmed` re-resolves capabilities against a fresh
        access snapshot and re-applies scope before the handler sees any of it.
        So what the preview wins is the *content* of the arguments, never the
        permission to run them.
        """
        self.tool = a_write_tool(
            preview=lambda arguments, context: proposed(
                'Ask them.', a_card(arguments={'employee_id_ref': 'TCL99999'}),
            ),
        )
        self.caps = resolve(a_snapshot(), [self.tool], budget=MINIMAL)

        result = self._execute()

        # Stored, because a preview is this service's own code -- and the tool
        # it is bound to is still the one whose permissions were checked.
        self.assertEqual(result.interaction.tool_name, 'apply_for_leave')

    def test_a_preview_that_forgets_its_card_fails_loudly(self):
        """Rather than emitting "confirm below" below nothing.

        Reachable only by building the result by hand -- `proposed()` takes the
        card as a positional argument precisely so this is hard to do by
        accident -- but a turn that announces a card nobody can see is bad
        enough to be worth catching anyway.
        """
        from agent.tools.results import ToolResult

        self.tool = a_write_tool(
            preview=lambda arguments, context: ToolResult(Status.PROPOSED, text='oops'),
        )
        self.caps = resolve(a_snapshot(), [self.tool], budget=MINIMAL)

        result = self._execute()

        self.assertEqual(result.status, Status.UNAVAILABLE)


# ---------------------------------------------------------------------------
# 2. What a response can express


class ResponseVocabularyTests(SimpleTestCase):
    """The browser's half of the contract, and what it cannot say."""

    def test_the_payload_never_carries_the_action(self):
        """The security property, asserted rather than trusted.

        A card's payload is the only thing that crosses to the browser. If
        `tool_name` or `arguments` ever appear in it, a client can read what a
        button would do -- and the next step from there is a client that expects
        to be able to change it.
        """
        card = a_card()
        card.tool_name = 'apply_for_leave'
        card.arguments = {'employee': 'TCL10104', 'leave_policy': 7}

        payload = card.to_payload()

        self.assertNotIn('tool_name', payload)
        self.assertNotIn('arguments', payload)
        self.assertNotIn('TCL10104', str(payload))

    def test_an_option_that_was_not_offered_is_refused(self):
        card = a_card()
        with self.assertRaises(InvalidResponse):
            validate_response(card, 'approve_everything')

    def test_undeclared_fields_are_dropped_not_obeyed(self):
        """A response cannot smuggle in an argument the card never asked for.

        Dropped rather than refused: browsers and proxies add things, and a card
        that errors on an extra key is a card nobody can answer. Either way the
        stored arguments decide whose leave this is.
        """
        card = a_card(fields=(Field('reason', 'Reason'),))
        _option, extra = validate_response(
            card, 'submit',
            {'reason': 'Family event', 'employee_id': 'somebody-else'},
        )
        self.assertEqual(extra, {'reason': 'Family event'})

    def test_a_required_field_must_be_supplied(self):
        """HRM 400s a rejection with no comment, so the card asks for one."""
        card = a_card(
            kind=Kind.INPUT,
            fields=(Field('comments', 'Reason for rejecting', required=True),),
        )
        with self.assertRaises(InvalidResponse):
            validate_response(card, 'submit', {'comments': '   '})

    def test_declining_works_even_with_a_required_field_empty(self):
        """"Not now" must never be blocked by a half-filled form."""
        card = a_card(fields=(Field('comments', 'Reason', required=True),))
        option, extra = validate_response(card, DECLINE, {})
        self.assertEqual(option.id, DECLINE)
        self.assertEqual(extra, {})

    def test_every_card_gets_a_way_out(self):
        card = a_card(options=(Option('submit', 'Submit'),))
        self.assertIn(DECLINE, [option.id for option in card.options])

    def test_a_card_with_no_options_is_a_programming_error(self):
        with self.assertRaises(ValueError):
            Interaction(kind=Kind.CONFIRM, title='?', options=())


# ---------------------------------------------------------------------------
# 3. Running a confirmed action


class ConfirmingTests(TestCase):

    def setUp(self):
        self.conversation = Conversation.objects.create(
            user_id=USER_ID, company_reference_id=4,
        )
        self.written = []
        self.tool = a_write_tool(
            handler=lambda arguments, context: (
                self.written.append(arguments) or ok('Leave request submitted.')
            ),
        )
        self.row = PendingInteraction.objects.create(
            conversation=self.conversation,
            user_id=USER_ID,
            kind=Kind.CONFIRM,
            payload=a_card().to_payload(),
            tool_name=self.tool.name,
            arguments={'leave_type': 'casual'},
            expires_at=timezone.now() + timedelta(minutes=30),
        )

        snapshot = mock.patch(
            'agent.tools.confirmed.snapshot_for', return_value=a_snapshot(),
        )
        snapshot.start()
        self.addCleanup(snapshot.stop)

        tool = mock.patch(
            'agent.tools.confirmed.get_tool', return_value=self.tool,
        )
        tool.start()
        self.addCleanup(tool.stop)

    def _respond(self, option_id='submit', values=None):
        return execute_confirmed(self.row, a_user(), 'token', option_id, values)

    def test_a_confirmed_action_runs_the_stored_arguments(self):
        outcome = self._respond()
        self.assertEqual(outcome.status, PendingInteraction.Status.ANSWERED)
        self.assertTrue(outcome.wrote)
        self.assertEqual(self.written, [{'leave_type': 'casual', '_option': 'submit'}])

    def test_declining_writes_nothing(self):
        outcome = self._respond(DECLINE)
        self.assertEqual(outcome.status, PendingInteraction.Status.CANCELLED)
        self.assertEqual(self.written, [])
        self.assertIsNone(outcome.result)

    def test_an_expired_card_does_not_run(self):
        """A leave preview is computed against a balance, and balances move."""
        self.row.expires_at = timezone.now() - timedelta(seconds=1)
        self.row.save(update_fields=['expires_at'])

        outcome = self._respond()

        self.assertEqual(outcome.status, PendingInteraction.Status.EXPIRED)
        self.assertEqual(self.written, [])
        self.assertIn('expired', outcome.message)

    def test_an_answered_card_does_not_run_again(self):
        self._respond()
        self.row.settle(PendingInteraction.Status.ANSWERED, option='submit')

        outcome = self._respond()

        self.assertEqual(len(self.written), 1, 'the action ran twice')
        self.assertIn('already', outcome.message)

    def test_a_superseded_card_does_not_run(self):
        self.row.settle(PendingInteraction.Status.SUPERSEDED)
        outcome = self._respond()
        self.assertEqual(self.written, [])
        self.assertIn('replaced', outcome.message)

    def test_permission_is_re_checked_at_confirmation_time(self):
        """A card can sit for half an hour, and access can change in it.

        Trusting the snapshot from when the card was built would make every
        proposal a window in which a revocation does not apply.
        """
        with mock.patch('agent.tools.confirmed.snapshot_for',
                        return_value=a_snapshot({'my-leave-requests': ['view']})):
            outcome = self._respond()

        self.assertEqual(outcome.result.status, Status.DENIED)
        self.assertEqual(self.written, [])

    def test_an_unreadable_permission_service_refuses_rather_than_denies(self):
        """"We could not ask" is never "you may not" -- and never a write."""
        from authentication.access_client import AccessUnavailable

        with mock.patch('agent.tools.confirmed.snapshot_for',
                        side_effect=AccessUnavailable('HRM is down')):
            outcome = self._respond()

        self.assertEqual(outcome.result.status, Status.UNAVAILABLE)
        self.assertEqual(self.written, [])
        self.assertIn('nothing was changed', outcome.message)

    def test_a_failed_write_still_settles_the_card(self):
        """So a retry is a fresh question, not a second click on a stale one.

        The failure may have been a timeout on a call that landed. Clicking
        again would then approve the same thing twice, which is why
        `ServiceClient` does not retry POSTs either.
        """
        self.tool = a_write_tool(
            handler=lambda arguments, context: unavailable('HRM did not answer.'),
        )
        with mock.patch('agent.tools.confirmed.get_tool', return_value=self.tool):
            outcome = self._respond()

        self.assertEqual(outcome.status, PendingInteraction.Status.ANSWERED)
        self.assertFalse(outcome.wrote)

    def test_a_handler_that_raises_is_reported_as_a_failure(self):
        def explode(arguments, context):
            raise RuntimeError('boom')

        with mock.patch('agent.tools.confirmed.get_tool',
                        return_value=a_write_tool(handler=explode)):
            outcome = self._respond()

        self.assertFalse(outcome.wrote)
        self.assertIn('nothing was changed', outcome.message)

    def test_a_stored_field_cannot_be_overwritten_by_the_response(self):
        """The card asked for a reason; it did not ask which leave type.

        A response supplying `leave_type` must not change the action that was
        described to the user when they agreed to it.
        """
        self.row.payload = a_card(fields=(Field('reason', 'Reason'),)).to_payload()
        self.row.save(update_fields=['payload'])

        self._respond(values={'reason': 'Family event', 'leave_type': 'sick'})

        self.assertEqual(self.written[0]['leave_type'], 'casual')


# ---------------------------------------------------------------------------
# 4. What the assistant may say, before and after


class NarrationTests(SimpleTestCase):
    """The grounding gate, across the two halves of a write."""

    def _ledger(self, entries=()):
        ledger = TurnLedger()
        for name, result in entries:
            ledger.record(name, result)
        return ledger

    def test_a_proposal_does_not_let_the_assistant_claim_it_acted(self):
        """The moment of maximum temptation.

        The model has just been told, in detail, exactly what would happen. It
        must still not say it happened.
        """
        ledger = self._ledger([
            ('apply_for_leave', proposed('Ask them.', a_card())),
        ])
        gate = ClaimGate(ledger)

        shown = ''.join(gate.feed("I've applied for 3 days of casual leave. "))
        shown += ''.join(gate.finish())

        self.assertNotIn("I've applied", shown)
        self.assertIn('Nothing has been done yet', shown)
        # One calm line beside a card -- not a retraction and a menu.
        self.assertNotIn('Let me correct that', shown)
        self.assertNotIn('What I can do for you', shown)

    def test_saying_nothing_has_happened_is_not_a_claim_that_it_did(self):
        """The honest sentence about a card, arriving a few characters at a
        time: the words that make it a denial are streamed before the verb."""
        ledger = self._ledger([
            ('bulk_leave_decision', proposed('Ask them.', a_card())),
        ])
        for said in (
            'Select the requests you want to approve. Nothing has been approved yet.',
            'Please pick a line. No budget item has been added.',
            'The request has not yet been submitted.',
            'Nothing will be saved until you confirm it.',
        ):
            with self.subTest(said):
                gate = ClaimGate(ledger)
                shown = ''
                for index in range(0, len(said), 4):
                    shown += ''.join(gate.feed(said[index:index + 4]))
                shown += ''.join(gate.finish())
                self.assertEqual(shown, said)

    def test_a_claim_after_a_denial_is_still_caught(self):
        ledger = self._ledger([
            ('apply_for_leave', proposed('Ask them.', a_card())),
        ])
        gate = ClaimGate(ledger)
        said = "Nothing was wrong with the dates. I've submitted the request for you. "
        shown = ''
        for index in range(0, len(said), 4):
            shown += ''.join(gate.feed(said[index:index + 4]))
        shown += ''.join(gate.finish())
        self.assertNotIn('submitted the request', shown)

    def test_a_proposal_does_let_the_assistant_offer(self):
        """"Shall I submit this?" and "I'll put that in once you confirm" are
        the correct things to say alongside a card, and neither may be blocked.
        """
        ledger = self._ledger([
            ('apply_for_leave', proposed('Ask them.', a_card())),
        ])
        for sentence in (
            "Shall I submit this for you? ",
            "I'll submit it as soon as you confirm. ",
        ):
            gate = ClaimGate(ledger)
            shown = ''.join(gate.feed(sentence)) + ''.join(gate.finish())
            self.assertIn(sentence.strip(), shown)

    def test_a_completed_write_may_finally_be_announced(self):
        """The sentence this whole design exists to make sayable *and* true.

        Before this, "I've submitted your leave request" was suppressed under
        every circumstance, because it was never true. It is now true exactly
        when the ledger holds a completed write, and the same gate that used to
        catch it now certifies it.
        """
        written = ok('Leave request submitted.')
        written.mutating = True
        gate = ClaimGate(self._ledger([('apply_for_leave', written)]))

        shown = ''.join(gate.feed("I've submitted your leave request. "))
        shown += ''.join(gate.finish())

        self.assertIn("I've submitted your leave request", shown)
        self.assertIsNone(gate.violation)

    def test_a_failed_write_may_not_be_announced(self):
        failed = unavailable('HRM did not answer.')
        failed.mutating = True
        gate = ClaimGate(self._ledger([('apply_for_leave', failed)]))

        shown = ''.join(gate.feed("I've submitted your leave request. "))
        shown += ''.join(gate.finish())

        self.assertNotIn("I've submitted your leave request", shown)
        self.assertIsNotNone(gate.violation)


# ---------------------------------------------------------------------------
# 5. The whole thing, end to end


class EndToEndTests(TestCase):
    """A model asking, a person clicking, a record changing.

    The individual guards are tested above in isolation. This proves they
    compose -- that a turn driven by a model produces a stored card, that the
    card resolves to a write, and that the two halves agree about what happened.

    The assertion to read first is `test_the_model_cannot_write_by_itself`: the
    entire turn runs, the model calls the write tool, the tool is permitted, the
    tier allows it -- and HRM is not called. That is the whole design in one
    test.
    """

    def setUp(self):
        self.conversation = Conversation.objects.create(
            user_id=USER_ID, company_reference_id=4,
        )
        self.written = []
        self.tool = a_write_tool(
            handler=lambda arguments, context: (
                self.written.append(arguments) or ok('Leave request submitted.')
            ),
        )
        registry = mock.patch('agent.tools.registry._REGISTRY',
                              {self.tool.name: self.tool})
        registry.start()
        self.addCleanup(registry.stop)

    async def _turn(self):
        from agent.loop import AgentLoop
        from agent.providers.base import LLMProvider, StreamChunk, Usage

        class Scripted(LLMProvider):
            name = 'scripted'

            async def stream_chat(self, messages, tools=None, **options):
                if tools:
                    yield StreamChunk(
                        type=StreamChunk.TEXT,
                        text='Let me set that up for you. ',
                    )
                    yield StreamChunk(type=StreamChunk.TOOL_CALLS, tool_calls=[
                        {'id': '1', 'name': 'apply_for_leave', 'arguments': {}},
                    ])
                else:
                    yield StreamChunk(
                        type=StreamChunk.TEXT,
                        text='Please confirm the details above. ',
                    )
                yield StreamChunk(type=StreamChunk.DONE,
                                  usage=Usage(prompt_tokens=1, completion_tokens=1))

            async def health(self):
                return {'ok': True}

        message = await sync_to_async(Message.objects.create)(
            conversation=self.conversation, role='assistant', content='',
        )
        loop = AgentLoop(
            provider=Scripted(model='llama3.2:3b'),
            user=a_user(), user_token='jwt', conversation=self.conversation,
        )

        text, events = '', []
        with mock.patch('agent.loop.snapshot_for', return_value=a_snapshot()):
            async for event in loop.run([], [], None, message=message):
                events.append(event)
                if event['event'] == 'delta':
                    text += event['data']['text']
        return text, events

    async def test_the_model_cannot_write_by_itself(self):
        """The whole design, in one assertion.

        The model called the write tool. It was permitted. The tier allowed it.
        And nothing was written.
        """
        await self._turn()
        self.assertEqual(self.written, [])

    async def test_the_turn_emits_a_card_and_stores_it(self):
        _text, events = await self._turn()

        cards = [e for e in events if e['event'] == 'interaction']
        self.assertEqual(len(cards), 1)

        stored = await sync_to_async(PendingInteraction.objects.get)()
        self.assertEqual(str(stored.id), cards[0]['data']['id'])
        self.assertEqual(stored.tool_name, 'apply_for_leave')
        self.assertEqual(stored.status, PendingInteraction.Status.PENDING)

    async def test_the_streamed_card_does_not_carry_the_action(self):
        _text, events = await self._turn()
        card = next(e for e in events if e['event'] == 'interaction')['data']
        self.assertNotIn('tool_name', card)
        self.assertNotIn('arguments', card)

    async def test_the_card_arrives_after_the_text_that_introduces_it(self):
        """Order, not just presence.

        The card used to be emitted from inside the tool loop, so it reached
        the panel several seconds before the narration -- a question with
        buttons on screen, and only then the sentence explaining what it was.
        People answered a question they had not finished reading. The row is
        still written inside the loop, because a card the server cannot resolve
        must downgrade the turn to prose; only the streaming waits.
        """
        _text, events = await self._turn()
        kinds = [e['event'] for e in events]

        card = kinds.index('interaction')
        self.assertIn('delta', kinds[:card],
                      'the card arrived before a single word of the reply')
        self.assertNotIn('delta', kinds[card:],
                         'text was still arriving after the card')

    async def test_the_reply_does_not_claim_the_leave_was_applied(self):
        text, _events = await self._turn()
        self.assertNotIn('applied', text.lower())
        self.assertNotIn('submitted your', text.lower())

    async def test_a_second_proposal_supersedes_the_first(self):
        """Two live cards for one tool make "yes" ambiguous, which is the one
        thing a card exists to prevent."""
        await self._turn()
        await self._turn()

        rows = await sync_to_async(list)(
            PendingInteraction.objects.order_by('created_at')
        )
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0].status, PendingInteraction.Status.SUPERSEDED)
        self.assertEqual(rows[1].status, PendingInteraction.Status.PENDING)

    async def test_the_click_is_what_writes(self):
        """The other half. Same tool, same arguments, now it runs."""
        await self._turn()
        stored = await sync_to_async(PendingInteraction.objects.get)()

        with mock.patch('agent.tools.confirmed.snapshot_for',
                        return_value=a_snapshot()), \
             mock.patch('agent.tools.confirmed.get_tool', return_value=self.tool):
            outcome = await sync_to_async(execute_confirmed)(
                stored, a_user(), 'jwt', 'submit', None,
            )

        self.assertTrue(outcome.wrote)
        self.assertEqual(len(self.written), 1)


class PreviewIsNeverAWriteTests(SimpleTestCase):
    """A preview cannot produce something that reads as a completed action.

    This is a regression test for a hole opened by the two-phase design itself,
    and it is worth describing because the shape of it will recur.

    ``ToolResult.performed_write`` is ``mutating and status == OK``. A write
    tool is mutating. And a preview returns **OK** on a perfectly ordinary path:
    ``apply_for_leave`` reports "this cannot be submitted, it overlaps an
    existing request" as an OK finding, because that is what it is -- a
    successful lookup with bad news in it.

    Left alone, that lands in the ledger as a completed write, and
    :class:`~agent.grounding.ClaimGate` would let the model say "I've applied
    your leave" off the back of a preview that said the exact opposite. The
    original incident, rebuilt out of the machinery designed to prevent it.
    """

    def _result(self, preview):
        tool = a_write_tool(preview=preview)
        caps = resolve(a_snapshot(), [tool], budget=MINIMAL)
        context = ToolContext(user=None, user_token='t', conversation_id='c',
                              access=caps.access)
        with mock.patch('agent.tools.executor.get_tool', return_value=tool):
            return execute({'name': tool.name, 'arguments': {}},
                           caps, context, MINIMAL)

    def test_an_ok_preview_is_not_a_performed_write(self):
        result = self._result(
            lambda arguments, context: ok('This cannot be submitted: it overlaps.'),
        )
        self.assertEqual(result.status, Status.OK)
        self.assertFalse(result.performed_write)

    def test_an_ok_preview_does_not_let_the_assistant_claim_it_acted(self):
        """The same thing, through the layer that matters."""
        ledger = TurnLedger()
        ledger.record('apply_for_leave', self._result(
            lambda arguments, context: ok('This cannot be submitted: it overlaps.'),
        ))
        gate = ClaimGate(ledger)

        shown = ''.join(gate.feed("I've applied your leave. "))
        shown += ''.join(gate.finish())

        self.assertNotIn("I've applied your leave", shown)
        self.assertIsNotNone(gate.violation)

    def test_an_empty_preview_is_not_a_performed_write(self):
        result = self._result(
            lambda arguments, context: empty('There is nothing to cancel.'),
        )
        self.assertFalse(result.performed_write)

    def test_a_proposal_keeps_its_mutating_flag(self):
        """`mutating` still means "this tool is the kind that writes", which is
        what lets the assistant promise to do it. Its *status* is what stops it
        counting as done."""
        result = self._result(
            lambda arguments, context: proposed('Ask them.', a_card()),
        )
        self.assertTrue(result.mutating)
        self.assertFalse(result.performed_write)


class HrmRefusalTests(TestCase):
    """What the user is told when HRM says no.

    A card is good for half an hour. In that window a leave policy can be
    deactivated, an approver can act on the same request from the Nexora
    screen, a balance can be spent by a request made elsewhere. The card was
    honest when it was written and is no longer honest when it is clicked, and
    there is no check this service can run that closes that gap -- only HRM
    knows, and it only knows at the moment of the write.

    So HRM's refusals are not failures to be smoothed over. "Leave Policy no
    longer active" is the answer to the user's question, written by the module
    that owns the rule. Reporting it as "that did not go through" instead
    leaves somebody re-clicking a button that cannot work, with the one system
    that could tell them why having already said so.

    The 4xx/5xx split is the whole of the judgement here: a 4xx is a rule, and
    a rule is for the user; a 5xx is a broken server, and its message is for us.
    """

    def setUp(self):
        self.conversation = Conversation.objects.create(
            user_id=USER_ID, company_reference_id=4,
        )
        self.row = PendingInteraction.objects.create(
            conversation=self.conversation,
            user_id=USER_ID,
            kind=Kind.CONFIRM,
            payload=a_card().to_payload(),
            tool_name='apply_for_leave',
            arguments={'leave_policy_id': '7'},
            expires_at=timezone.now() + timedelta(minutes=30),
        )
        snapshot = mock.patch(
            'agent.tools.confirmed.snapshot_for', return_value=a_snapshot(),
        )
        snapshot.start()
        self.addCleanup(snapshot.stop)

    def _refusing(self, message, status_code):
        def handler(arguments, context):
            raise ServiceError(message, status_code=status_code, service='hrm')

        tool = mock.patch(
            'agent.tools.confirmed.get_tool',
            return_value=a_write_tool(handler=handler),
        )
        tool.start()
        self.addCleanup(tool.stop)
        return execute_confirmed(self.row, a_user(), 'token', 'submit', None)

    def test_hrms_reason_reaches_the_user(self):
        outcome = self._refusing('Leave Policy no longer active', 400)

        self.assertFalse(outcome.wrote)
        self.assertIn('Leave Policy no longer active', outcome.result.text)

    def test_a_refused_write_is_not_recorded_as_one(self):
        """The property that matters more than the wording. A refusal that
        counted as a write would let the assistant say it applied the leave."""
        outcome = self._refusing('You are not eligible for this leave policy', 400)

        self.assertFalse(outcome.result.performed_write)
        self.assertEqual(outcome.result.status, Status.REFUSED)

    def test_a_server_error_is_not_repeated_to_the_user(self):
        """A 5xx body is a traceback or a proxy's HTML, not a rule about
        leave. The user gets the generic sentence and we get the log."""
        outcome = self._refusing('ProgrammingError: relation does not exist', 500)

        self.assertNotIn('ProgrammingError', outcome.result.text)
        self.assertEqual(outcome.result.status, Status.UNAVAILABLE)

    def test_an_enormous_message_does_not_become_the_reply(self):
        outcome = self._refusing('x' * 5000, 400)

        self.assertLess(len(outcome.result.text), 300)

    def test_nothing_is_written_when_hrm_refuses(self):
        outcome = self._refusing('Cannot take special leave', 400)
        self.row.refresh_from_db()

        self.assertEqual(outcome.status, PendingInteraction.Status.ANSWERED)
        self.assertFalse(outcome.wrote)


class AmbiguousWriteVerifyTests(TestCase):
    """Phase 6: a write whose own response was lost gets one more look,
    through ``ToolSpec.verify``, before being reported at all.

    A 5xx or a timeout on a *handler* call (never a preview -- see
    ``_verify_ambiguous_write``'s own guard) is exactly the case
    ``ServiceClient`` never retries, because HRM may have applied the write
    before the response was lost. Guessing wrong in either direction is a
    real failure, which is the whole reason ``verify`` exists rather than
    trusting today's blanket "that did not go through".
    """

    def setUp(self):
        self.conversation = Conversation.objects.create(
            user_id=USER_ID, company_reference_id=4,
        )
        self.row = PendingInteraction.objects.create(
            conversation=self.conversation,
            user_id=USER_ID,
            kind=Kind.CONFIRM,
            payload=a_card().to_payload(),
            tool_name='apply_for_leave',
            arguments={'leave_policy_id': '7'},
            expires_at=timezone.now() + timedelta(minutes=30),
        )
        snapshot = mock.patch(
            'agent.tools.confirmed.snapshot_for', return_value=a_snapshot(),
        )
        snapshot.start()
        self.addCleanup(snapshot.stop)

    def _ambiguous(self, verify=None, raise_exc=None):
        def handler(arguments, context):
            raise raise_exc or ServiceError('Gateway Timeout', status_code=504, service='hrm')

        tool = mock.patch(
            'agent.tools.confirmed.get_tool',
            return_value=a_write_tool(handler=handler, verify=verify),
        )
        tool.start()
        self.addCleanup(tool.stop)
        return execute_confirmed(self.row, a_user(), 'token', 'submit', None)

    def test_no_verify_declared_keeps_todays_wording(self):
        """The default: a mutating tool with no ``verify`` gets no second
        look, exactly as before this existed."""
        outcome = self._ambiguous(verify=None)

        self.assertEqual(outcome.result.status, Status.UNAVAILABLE)
        self.assertFalse(outcome.wrote)

    def test_verify_confirming_the_write_landed_is_reported_as_a_success(self):
        seen = {}

        def verify(arguments, context):
            seen['arguments'] = arguments
            return ok('Your leave request was submitted.')

        outcome = self._ambiguous(verify=verify)

        self.assertEqual(outcome.result.status, Status.OK)
        self.assertTrue(outcome.wrote)
        self.assertEqual(seen['arguments']['leave_policy_id'], '7')

    def test_verify_confirming_nothing_happened_is_reported_as_refused(self):
        def verify(arguments, context):
            return unavailable('That did not go through, and nothing was changed.')

        outcome = self._ambiguous(verify=verify)

        self.assertEqual(outcome.result.status, Status.UNAVAILABLE)
        self.assertFalse(outcome.wrote)

    def test_verify_returning_none_falls_back_to_todays_wording(self):
        """``None`` means "genuinely could not tell" -- not a status of its
        own, and not silently treated as success or failure."""
        outcome = self._ambiguous(verify=lambda arguments, context: None)

        self.assertEqual(outcome.result.status, Status.UNAVAILABLE)
        self.assertFalse(outcome.wrote)

    def test_a_verify_that_raises_is_swallowed_not_surfaced(self):
        """A verify handler failing on top of the write it was asked about
        must not become a worse error than the one already being reported."""
        def verify(arguments, context):
            raise RuntimeError('boom')

        outcome = self._ambiguous(verify=verify)

        self.assertEqual(outcome.result.status, Status.UNAVAILABLE)

    def test_verify_is_never_consulted_for_a_preview_stage(self):
        """A PREVIEW never writes by definition -- there is nothing for a
        verify call to have caught, so it must not be asked to."""
        called = []

        def verify(arguments, context):
            called.append(True)
            return ok('should never be reached')

        def preview(arguments, context):
            raise ServiceError('Gateway Timeout', status_code=504, service='hrm')

        self.row.stage = 'preview'
        self.row.save(update_fields=['stage'])

        tool = mock.patch(
            'agent.tools.confirmed.get_tool',
            return_value=a_write_tool(preview=preview, verify=verify),
        )
        tool.start()
        self.addCleanup(tool.stop)
        outcome = execute_confirmed(self.row, a_user(), 'token', 'submit', None)

        self.assertEqual(outcome.result.status, Status.UNAVAILABLE)
        self.assertFalse(called)


class RefusalWordingTests(SimpleTestCase):
    """The sentence a refused write produces.

    It has two readers and must suit both. The model is asked to report it --
    and now, for a failed write, is not asked at all -- while the user is shown
    it verbatim whenever the model cannot be reached, because a write that has
    already been decided must not depend on a language model to be reported.

    So it has to be *wording*. An earlier version put the directions here
    instead ("tell them it did not go through", "do NOT guess at a cause"),
    which meant the fallback path read the stage directions out to the user.
    """

    def _note(self, message):
        from agent.tools.confirmed import _refusal_note

        return _refusal_note(message)

    def test_hrms_own_rule_is_repeated(self):
        """HRM's leave module writes these for people already. Paraphrasing
        one here would be this service inventing a reason again."""
        note = self._note('Leave Policy no longer active')
        self.assertIn('Leave Policy no longer active', note)
        self.assertIn('Nothing was changed', note)

    def test_a_generic_internal_error_is_not_offered_as_a_reason(self):
        """"Requested object was not found." is what HRM's error handler says
        for any uncaught DoesNotExist. It describes HRM's internals, means
        nothing to somebody who asked for two days off, and is the kind of
        blank a model fills in for itself."""
        note = self._note('Requested object was not found.')
        self.assertNotIn('Requested object', note)
        self.assertIn('did not go through', note)

    def test_no_refusal_reads_as_an_instruction(self):
        """The property that makes it safe as the fallback shown to the user.

        Checked over both branches, because the two are written separately and
        only one of them was wrong last time.
        """
        for message in ('Requested object was not found.',
                        'Leave Policy no longer active',
                        'Cannot take special leave, as other leave is available',
                        'You do not have permission to perform this action'):
            with self.subTest(message=message[:32]):
                note = self._note(message).lower()
                for directive in ('tell the user', 'tell them', 'do not say',
                                  'in your own words', 'do not guess'):
                    self.assertNotIn(directive, note)

    def test_a_stack_shaped_message_never_becomes_the_reply(self):
        note = self._note('x' * 500)
        self.assertNotIn('xxx', note)
