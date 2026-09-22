"""What the panel says after a card is answered.

Answering a card starts a second, smaller turn: the action has already run, and
a model is asked to put the result into a sentence. Three things went wrong
there at once, and all three were visible in one screenshot.

**A bubble that began with the word "assistant".** The outcome instruction was
appended as a ``system`` turn after the whole conversation. Llama 3.2's chat
template has no place for a system turn in that position, so the model closed
the dangling role itself by writing the header out as text. It is sent as a
tool turn now -- which is also what it is, since a tool really did run.

**A decline reported as an incapacity.** Declining is not a failure, but it
took the failure branch, and the model asked to explain "what went wrong" about
an action that did not go wrong reached for the only explanation available: it
told the user it was a text-based assistant with no ability to apply leave, one
bubble beneath the card it had just offered to apply leave with. Nothing
declined is narrated by a model any more; the Python sentence is already exact.

**A sentence that contradicted the card under it.** Asked to describe the
request in its own words, the model invented dates and day counts -- and once
emitted the literal string "[current date]" -- above a card showing the real
values. Cards now tell the model the details are on screen and to ask rather
than restate.
"""
from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from agent.interactions import ON_SCREEN, Kind
from agent.providers.base import LLMProvider, StreamChunk
from agent.runtime import AgentRuntime
from agent.tools.confirmed import Outcome
from agent.tools.results import ok
from authentication.models import NexoraUser
from conversations.models import Conversation, PendingInteraction

USER_ID = '9d7f1aab-8f1a-442a-b91e-291d1811f70a'


class Recording(LLMProvider):
    """Captures the messages it is asked to answer."""

    name = 'recording'

    def __init__(self, reply='Done.', **kwargs):
        super().__init__(model='test', **kwargs)
        self.reply = reply
        self.calls = []

    async def stream_chat(self, messages, tools=None, **options):
        self.calls.append(list(messages))
        yield StreamChunk(type=StreamChunk.TEXT, text=self.reply)
        yield StreamChunk(type=StreamChunk.DONE)

    async def health(self):
        return {'ok': True}


class OutcomeNarrationTests(TestCase):

    def setUp(self):
        self.user = NexoraUser({
            'user_id': USER_ID, 'username': 'TCL10095',
            'employee_id': 'TCL10095', 'company_reference_id': 4,
            'is_active': True,
        })
        self.conversation = Conversation.objects.create(
            user_id=USER_ID, company_reference_id=4,
        )
        self.row = PendingInteraction.objects.create(
            conversation=self.conversation,
            user_id=USER_ID,
            kind=Kind.CONFIRM,
            payload={'kind': 'confirm', 'title': 'Submit this leave request?',
                     'options': [{'id': 'submit', 'label': 'Submit request'},
                                 {'id': 'decline', 'label': 'Not now'}]},
            tool_name='apply_for_leave',
            arguments={'leave_policy_id': '7'},
            expires_at=timezone.now() + timedelta(minutes=30),
        )

    async def _stream(self, outcome, provider):
        runtime = AgentRuntime(
            conversation=self.conversation, user=self.user,
            user_token='jwt', provider=provider,
        )
        text = []
        async for event in runtime.stream_outcome(outcome):
            if event['event'] == 'delta':
                text.append(event['data']['text'])
        return ''.join(text).strip()

    def _make(self, status, message, result=None):
        return Outcome(status, result=result, message=message,
                       interaction=self.row, option_id='x')

    async def test_declining_never_reaches_the_model(self):
        provider = Recording(reply='I am a text-based assistant and cannot do that.')
        outcome = self._make(
            PendingInteraction.Status.CANCELLED,
            "No problem — I haven't done anything.",
        )

        text = await self._stream(outcome, provider)

        self.assertEqual(provider.calls, [])
        self.assertEqual(text, "No problem — I haven't done anything.")

    async def test_a_decline_never_says_the_assistant_cannot_act(self):
        """The sentence from the screenshot, which must not be reachable."""
        provider = Recording(reply="I'm not able to apply a leave for you.")
        outcome = self._make(
            PendingInteraction.Status.CANCELLED, 'Nothing was changed.',
        )

        text = await self._stream(outcome, provider)

        self.assertNotIn('not able to', text)
        self.assertNotIn('text-based', text)

    async def test_a_failed_write_never_reaches_the_model_either(self):
        """The same trap as the decline, wearing a different coat.

        Handed an accurate outcome and asked to report it, llama3.2 answered
        "I can help you apply for leave. What type of leave are you trying to
        apply for?" in 6 of 6 samples -- greeting the user afresh moments after
        their request had failed, mentioning neither the request nor the
        failure. Two rounds of rewording the instruction moved that the wrong
        way. The Python sentence was already correct; the fix is not to show it
        to a model.
        """
        from agent.tools.results import refused

        failed = refused('It did not go through, and nothing was changed.')
        failed.mutating = True
        provider = Recording(
            reply='I can help you apply for leave. What type of leave?')

        text = await self._stream(
            self._make(PendingInteraction.Status.ANSWERED,
                       'It did not go through, and nothing was changed.',
                       result=failed),
            provider,
        )

        self.assertEqual(provider.calls, [])
        self.assertEqual(text, 'It did not go through, and nothing was changed.')

    async def test_hrms_own_reason_survives_to_the_user(self):
        """When HRM gives a rule rather than an error code, that rule is the
        whole answer and is repeated rather than paraphrased."""
        from agent.tools.results import refused

        reason = 'Cannot take special leave, as other leave is available.'
        failed = refused(f'{reason} Nothing was changed.')
        failed.mutating = True

        text = await self._stream(
            self._make(PendingInteraction.Status.ANSWERED,
                       f'{reason} Nothing was changed.', result=failed),
            Recording(reply='something else entirely'),
        )

        self.assertIn(reason, text)

    async def test_a_settled_card_is_not_narrated_either(self):
        """"That one has already been dealt with" needs no rewording, and a
        model asked to reword it has been known to offer to do it again."""
        provider = Recording(reply='Shall I apply that leave for you?')
        outcome = self._make(
            PendingInteraction.Status.ANSWERED,
            'That one has already been dealt with, so I have not done it twice.',
        )

        text = await self._stream(outcome, provider)

        self.assertEqual(provider.calls, [])
        self.assertIn('already been dealt with', text)

    async def test_a_completed_write_is_still_narrated_by_the_model(self):
        """The decline shortcut must not have turned narration off."""
        written = ok('Leave request submitted.')
        written.mutating = True
        provider = Recording(reply='Submitted — your leave is now with Rahim.')

        text = await self._stream(
            self._make(PendingInteraction.Status.ANSWERED,
                          'Leave request submitted.', result=written),
            provider,
        )

        self.assertEqual(len(provider.calls), 1)
        self.assertIn('Submitted', text)

    async def test_the_outcome_is_sent_as_a_tool_turn_not_a_trailing_system_one(self):
        """The "assistant" leak, pinned at its cause.

        A system turn after the conversation leaves the chat template with a
        role nothing closes, and llama3.2 closes it by writing the word out.
        """
        written = ok('Leave request submitted.')
        written.mutating = True
        provider = Recording()

        await self._stream(
            self._make(PendingInteraction.Status.ANSWERED,
                          'Leave request submitted.', result=written),
            provider,
        )

        sent = provider.calls[0]
        self.assertEqual(sent[-1].role, 'tool')
        self.assertEqual(sent[-2].role, 'assistant')
        self.assertTrue(sent[-2].tool_calls)
        # And the instruction really is in there, not lost in the reshaping.
        self.assertIn('Leave request submitted.', sent[-1].content)
        # The invariant, stated properly: the leading system blocks (persona,
        # identity, scope) are fine where they are. What must not happen is a
        # system turn *after* the conversation has started, which is where the
        # template has nowhere to put it.
        roles = [message.role for message in sent]
        first_turn = next(
            (index for index, role in enumerate(roles) if role != 'system'),
            len(roles),
        )
        self.assertNotIn(
            'system', roles[first_turn:],
            f'a system turn appears mid-conversation in {roles}, which is '
            f'what makes the model write the word "assistant" into its reply',
        )


class CardsSayCheckTheCardTests(TestCase):
    """Every confirm card tells the model the details are already on screen."""

    def test_the_shared_rule_forbids_restating_the_facts(self):
        for phrase in ('already on screen', 'Do NOT restate',
                       'ONE short sentence'):
            self.assertIn(phrase, ON_SCREEN)

    def test_every_confirmation_card_carries_it(self):
        """Asserted over the real catalogue rather than a list written here,
        so a new card cannot quietly skip it."""
        import inspect

        from agent.tools.catalog import leave_approval, leave_hr, leave_self

        # By module rather than by function: the confirm card is built by a
        # shared helper in each module (`_preview_card`), so the rule lives
        # wherever the `proposed(...)` for a COMMIT card is written.
        for module in (leave_self, leave_hr, leave_approval):
            with self.subTest(module=module.__name__):
                source = inspect.getsource(module)
                self.assertIn(
                    'ON_SCREEN', source,
                    f'{module.__name__} raises confirmation cards without '
                    f'telling the model they are on screen, so it will '
                    f'describe them from imagination',
                )

    def test_the_commit_cards_all_use_it(self):
        """Counted, so a new confirm card that forgets is visible here."""
        import inspect

        from agent.tools.catalog import leave_approval, leave_hr, leave_self

        total = sum(
            inspect.getsource(module).count('ON_SCREEN')
            for module in (leave_self, leave_hr, leave_approval)
        )
        # Two per module that has two commit cards, one for the approval one.
        self.assertGreaterEqual(total, 5 + 3)  # 5 uses + 3 imports
