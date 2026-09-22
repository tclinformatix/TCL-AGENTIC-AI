"""Answering a follow-up about something already looked up.

A turn's tool results were discarded when the turn ended. Only the assistant's
prose survived into the next prompt, and prose loses things: the balance tool
reported "Medical Leave: 5 left of 14 (6 used) (3 awaiting approval)" and the
model's retelling of it kept "awaiting approval" but dropped the 3.

So when the next question was "how many are awaiting approval in medical
leave?", the model had nothing to answer from. It did what a model does with a
question it cannot answer and a list of tools it can call: it picked one. The
question was about the user's own balance; the tool it picked was the approvals
queue; and the answer the user got was "I can only show leave requests for the
user's team or company."

Nothing failed. No tool errored, no permission was missing, no honesty rule was
broken. The assistant simply could not remember what it had said one message
earlier, and every layer downstream faithfully served the wrong question.

These tests cover the fix and, more importantly, its edges: what is carried,
what is not, and what carried evidence is allowed to justify.
"""
from types import SimpleNamespace

from django.test import SimpleTestCase, override_settings

from agent.context import build_messages, carried_findings, proposed_cards
from agent.grounding import ClaimGate, TurnLedger


def a_row(role, content, blocks=None):
    return SimpleNamespace(
        role=role, content=content, blocks=blocks, tool_calls=None,
        tool_call_id=None, name=None, status='complete',
    )


BALANCE = ('Leave balance for 2026 — 18 days remaining in total:\n'
           '- Medical Leave: 5 left of 14 (6 used) (3 awaiting approval)')


def a_history(turns=1):
    history = []
    for index in range(turns):
        history.append(a_row('user', f'question {index}'))
        history.append(a_row(
            'assistant', 'Here is your balance.',
            {'findings': [{'tool': 'leave_balance', 'text': BALANCE}]},
        ))
    return history


class WhatIsCarriedTests(SimpleTestCase):

    def test_a_previous_turns_findings_are_replayed(self):
        message = carried_findings(a_history())

        self.assertIsNotNone(message)
        self.assertEqual(message.role, 'system')
        # The figure the prose dropped, which is the whole point.
        self.assertIn('3 awaiting approval', message.content)
        self.assertIn('leave_balance', message.content)

    def test_a_conversation_with_no_findings_carries_nothing(self):
        """``None``, not an empty block: the caller uses it to decide whether
        the model was given anything at all."""
        self.assertIsNone(carried_findings([a_row('user', 'hello')]))
        self.assertIsNone(carried_findings([a_row('assistant', 'hi', None)]))
        self.assertIsNone(carried_findings([a_row('assistant', 'hi', {})]))

    @override_settings(NEXORA_AI_CARRIED_FINDING_TURNS=2)
    def test_only_the_most_recent_turns_are_carried(self):
        """Data goes stale. A balance from twenty messages ago should be looked
        up again, not quoted forever."""
        history = []
        for index in range(5):
            history.append(a_row(
                'assistant', 'x',
                {'findings': [{'tool': 'leave_balance', 'text': f'finding {index}'}]},
            ))

        content = carried_findings(history).content

        self.assertIn('finding 4', content)
        self.assertIn('finding 3', content)
        self.assertNotIn('finding 0', content)

    @override_settings(NEXORA_AI_CARRIED_FINDING_CHARS=60)
    def test_the_block_is_capped_and_drops_the_oldest_first(self):
        """It rides in every later prompt, so it cannot grow without limit --
        and when the cap bites it must keep what the current question is most
        likely about."""
        history = [
            a_row('assistant', 'x',
                  {'findings': [{'tool': 't', 'text': 'OLDEST ' + 'a' * 40}]}),
            a_row('assistant', 'x',
                  {'findings': [{'tool': 't', 'text': 'NEWEST ' + 'b' * 40}]}),
        ]

        content = carried_findings(history).content

        self.assertIn('NEWEST', content)
        self.assertNotIn('OLDEST', content)


class WhereItSitsTests(SimpleTestCase):
    """Placement, which is not cosmetic."""

    def test_the_block_sits_before_the_final_user_turn(self):
        """A system turn *after* the last user turn leaves the chat template
        with a dangling role, and llama3.2 answers it by opening its reply with
        the literal word "assistant"."""
        history = a_history() + [a_row('user', 'and how many are pending?')]
        findings = carried_findings(history)

        messages = build_messages(history, findings=findings)

        roles = [message.role for message in messages]
        self.assertEqual(roles[-1], 'user')
        self.assertEqual(messages[roles.index('system', 1)].role, 'system')
        self.assertIn(findings, messages)
        self.assertLess(messages.index(findings), len(messages) - 1)

    def test_it_is_still_late_in_the_prompt(self):
        """Near the end is where a small model attends. Before the question,
        but after the conversation -- not up with the persona."""
        history = a_history(turns=2) + [a_row('user', 'follow up')]
        findings = carried_findings(history)

        messages = build_messages(history, findings=findings)

        self.assertGreater(messages.index(findings), len(messages) // 2)


class WhatCarriedEvidenceJustifiesTests(SimpleTestCase):
    """The judgement call, stated as tests.

    Carried findings let the assistant *discuss data it already fetched*. They
    must never let it claim it *did something*.
    """

    def test_a_read_claim_is_allowed_when_findings_were_carried(self):
        ledger = TurnLedger()
        ledger.carried = True
        gate = ClaimGate(ledger)

        emitted = ''.join(gate.feed('You have 3 days awaiting approval. '))
        emitted += ''.join(gate.finish())

        self.assertIn('3 days', emitted)
        self.assertEqual(ledger.violations, [])

    def test_the_same_claim_is_blocked_with_nothing_carried(self):
        """Unchanged behaviour, and the reason this module exists."""
        ledger = TurnLedger()
        gate = ClaimGate(ledger)

        emitted = ''.join(gate.feed('You have 3 days awaiting approval. '))
        emitted += ''.join(gate.finish())

        self.assertNotIn('3 days', emitted)

    def test_carrying_findings_never_supports_a_write_claim(self):
        """The line that must not move. Something looked up three messages ago
        is not something done now."""
        ledger = TurnLedger()
        ledger.carried = True

        self.assertFalse(ledger.performed_write)

        gate = ClaimGate(ledger)
        emitted = ''.join(gate.feed("I've applied your leave. "))
        emitted += ''.join(gate.finish())

        self.assertNotIn('applied your leave', emitted)


class ProposedCardsTests(SimpleTestCase):
    """Giving the assistant back its own side of the conversation.

    A card's contents reach the user and nothing else. The reply says "please
    check the card" -- deliberately, because when the model described the card
    it invented the dates -- and the card itself is rendered from a
    `PendingInteraction` row rather than being part of the transcript. Both
    decisions are right, and together they left the model unable to see what it
    had just proposed.

    From conversation "Wrong idea of work": the assistant proposed one day of
    casual leave, the user answered "no -- tomorrow and the day after, for two
    days", and the assistant raised another card knowing neither what it had
    offered nor what was wrong with it. The user said no three times.
    """

    def _cards(self, *specs):
        return [
            {'title': title, 'facts': facts, 'state': state}
            for title, facts, state in specs
        ]

    def test_the_facts_of_a_card_come_back(self):
        block = proposed_cards(self._cards((
            'Submit this leave request?',
            [{'label': 'Leave type', 'value': 'Casual Leave'},
             {'label': 'Dates', 'value': '22 September 2026'}],
            'waiting for the user',
        )))

        self.assertIsNotNone(block)
        self.assertEqual(block.role, 'system')
        self.assertIn('Casual Leave', block.content)
        self.assertIn('22 September 2026', block.content)

    def test_it_says_a_correction_should_keep_the_rest(self):
        """The instruction that turns "no, tomorrow" into an edit rather than
        a fresh guess."""
        block = proposed_cards(self._cards(
            ('Submit this leave request?', [], 'waiting for the user'),
        ))
        self.assertIn('correcting', block.content)

    def test_a_declined_card_is_described_as_declined(self):
        """Read from the live row, not frozen when it was shown. An assistant
        that keeps nagging about something already refused is the same failure
        as one that forgets what it offered."""
        block = proposed_cards(self._cards(
            ('Submit this leave request?', [], 'declined'),
        ))
        self.assertIn('declined', block.content)
        self.assertNotIn('waiting', block.content)

    def test_no_cards_means_no_block(self):
        self.assertIsNone(proposed_cards([]))

    def test_cards_and_findings_can_both_be_carried(self):
        history = a_history()
        blocks = [carried_findings(history),
                  proposed_cards(self._cards(('A card?', [], 'declined')))]

        messages = build_messages(
            history + [a_row('user', 'no, tomorrow')], findings=blocks,
        )

        self.assertEqual(messages[-1].role, 'user')
        for block in blocks:
            self.assertIn(block, messages)


class HistoryIsProseTests(SimpleTestCase):
    """What a stored turn becomes when it is replayed into a prompt.

    `Message.tool_calls` is an **audit log**, not a transcript turn. It holds
    what the grounding ledger recorded -- `{"tool": "leave_balance", "status":
    "ok", ...}` -- and for a long time `build_messages` handed it to the
    provider as that provider's `tool_calls`.

    There is no `name` key anywhere in that shape, so every replayed call went
    out with an empty function name. OpenAI refuses the whole request for it
    (`Invalid 'messages[9].tool_calls[0].function.name': empty string`), which
    meant every message after the first successful lookup in a conversation
    failed -- the user asked for their balance, got it, asked to apply for
    leave, and the turn died. Ollama accepted the same thing silently and fed
    the model a malformed assistant turn instead, which is the quieter and
    worse of the two.

    Correcting the shape would not have been enough. A provider that accepts an
    assistant turn carrying `tool_calls` requires the matching `role: tool`
    results to follow it, and nothing in this service ever stores one. What
    those calls found is replayed separately and properly, as findings.
    """

    def _wire(self, history):
        return build_messages(history)

    def test_an_audit_log_never_leaves_as_a_tool_call(self):
        row = a_row('assistant', 'You have 19 days left.')
        row.tool_calls = [{'tool': 'leave_balance', 'status': 'ok',
                           'service': 'hrm', 'mutating': False}]

        for message in self._wire([a_row('user', 'balance?'), row]):
            self.assertFalse(getattr(message, 'tool_calls', None),
                             f'{message.role} turn carried tool_calls')

    def test_no_replayed_turn_claims_to_answer_a_tool_call(self):
        """`tool_call_id` on a replayed turn points at a call that is not in
        the prompt, because the call it names was never stored either."""
        row = a_row('assistant', 'Done.')
        row.tool_call_id = 'call_1'

        for message in self._wire([a_row('user', 'hi'), row]):
            self.assertFalse(getattr(message, 'tool_call_id', None))

    def test_the_words_still_survive(self):
        """The turn is still context; only its bookkeeping is dropped."""
        history = [a_row('user', 'balance?'),
                   a_row('assistant', 'You have 19 days left.')]
        content = [m.content for m in self._wire(history)]
        self.assertIn('You have 19 days left.', content)

    def test_a_turn_with_no_words_is_not_replayed_at_all(self):
        """It used to survive on the strength of its audit log alone, which is
        how an empty assistant turn reached the prompt."""
        row = a_row('assistant', '')
        row.tool_calls = [{'tool': 'leave_balance', 'status': 'ok'}]

        self.assertNotIn('', [m.content for m in self._wire([row])
                              if m.role == 'assistant'])
