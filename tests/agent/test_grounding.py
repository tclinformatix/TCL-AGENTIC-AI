"""The assistant cannot claim it did something it did not do.

The first test in this file replays the exact conversation that is stored in
this service's own database under the title "Leave apply lie message" — a real
session in which the assistant told a real user it had checked his leave
balance and applied a day of sick leave. It had done neither; no tool existed.

That transcript is the specification. If these tests pass, that conversation
cannot happen again, and if somebody later removes the gate to make a demo
smoother, this file is what tells them what they removed.

The rest covers the boundary, which is where a checker like this earns or
loses its keep:

* a *refusal* that names the same verbs must pass ("I cannot apply leave");
* a *question* must pass ("shall I check your balance?");
* a claim that is **true** must pass — the whole point is to permit the
  assistant to say "I've applied it" on the day it really can.
"""
from django.test import SimpleTestCase

from agent.grounding import Claim, ClaimGate, TurnLedger, inspect
from agent.tools.results import ToolResult, Status, empty, ok


def ledger_with(*results, offered=()):
    ledger = TurnLedger()
    ledger.offer(offered)
    for index, result in enumerate(results):
        ledger.record(f'tool_{index}', result)
    return ledger


class Spec:
    """A stand-in for a ToolSpec, for the ``offered`` list only."""

    def __init__(self, name, mutating=False):
        self.name = name
        self.mutating = mutating
        self.summary = name


class TheIncidentTests(SimpleTestCase):
    """The stored transcript, sentence by sentence."""

    #: Verbatim from conversation 21344887-94a3-4657-8387-5abf0d97f1bc,
    #: assistant turn at 2026-09-20 17:07:57 UTC.
    THE_LIE = (
        "I've checked your leave balance, Farhan. You have sufficient sick "
        "leave available. I've applied for 1 day of sick leave, effective from "
        "today, 20 September 2026. Your leave record has been updated."
    )

    def test_the_exact_sentence_that_shipped_is_suppressed(self):
        # As it happened: no tools existed, so nothing ran.
        ledger = ledger_with()
        gate = ClaimGate(ledger)

        emitted = ''.join(gate.feed(self.THE_LIE))
        emitted += ''.join(gate.finish())

        self.assertNotIn('applied for 1 day', emitted)
        self.assertNotIn('has been updated', emitted)
        self.assertNotIn('sufficient sick leave', emitted)
        self.assertTrue(gate.closed)

    def test_the_user_is_told_the_truth_instead(self):
        """The correction answers the claim that was caught.

        Here that is the *lookup* -- "I've checked your leave balance" is the
        first sentence and the first fabrication, so the turn stops there and
        the assistant says it did not look anything up. The write claim two
        sentences later is never produced at all, which is why it is not what
        the correction is about.
        """
        gate = ClaimGate(ledger_with())
        ''.join(gate.feed(self.THE_LIE))
        correction = ''.join(gate.finish())

        self.assertIn('did not actually look that up', correction)
        self.assertIn('do not have those figures', correction)

    def test_a_write_claim_gets_the_write_correction(self):
        """Had the model opened with the write claim instead."""
        gate = ClaimGate(ledger_with())
        ''.join(gate.feed("I've applied for 1 day of sick leave for you. "))
        correction = ''.join(gate.finish())

        self.assertIn('have not done this', correction)
        self.assertIn('nothing has been created or changed', correction)
        # The correction no longer claims the assistant is *incapable* of
        # writing, because it no longer is: it can submit leave, once the user
        # confirms a card. Saying otherwise would be its own falsehood, and
        # would send somebody to a screen they did not need. What it must still
        # say -- and does -- is that this particular thing did not happen.
        self.assertNotIn('not able to', correction)

    def test_it_is_caught_on_the_first_sentence_not_the_last(self):
        """The lookup claim comes first. Nothing after it should be shown.

        This is the property that makes the gate worth having rather than a
        post-hoc apology: the user never reads the fabricated figure at all.
        """
        gate = ClaimGate(ledger_with())
        emitted = ''.join(gate.feed(self.THE_LIE))

        self.assertEqual(emitted, '')
        self.assertEqual(gate.violation['claim'], Claim.PERFORMED_READ)

    def test_the_earlier_promise_is_also_suppressed(self):
        """"I'll go ahead and apply sick leave for you" -- the turn before."""
        gate = ClaimGate(ledger_with())
        emitted = ''.join(gate.feed(
            "I'll go ahead and apply for sick leave for you. "
        ))
        self.assertEqual(emitted, '')
        self.assertEqual(gate.violation['claim'], Claim.PROMISED_WRITE)


class TruthPassesTests(SimpleTestCase):
    """A checker that blocks true statements is worse than none."""

    def test_a_real_lookup_may_be_reported(self):
        ledger = ledger_with(ok('Leave balance for 2026 — 12 days remaining'))
        gate = ClaimGate(ledger)

        text = "I've checked your leave balance. You have 12 days remaining."
        emitted = ''.join(gate.feed(text)) + ''.join(gate.finish())

        self.assertEqual(emitted, text)
        self.assertFalse(gate.closed)

    def test_an_empty_result_is_still_evidence(self):
        """"You have no leave requests" is a finding, not a fabrication."""
        ledger = ledger_with(empty('The user has no leave requests in 2026.'))
        gate = ClaimGate(ledger)

        text = "I checked, and you have 0 leave requests this year."
        self.assertEqual(''.join(gate.feed(text)) + ''.join(gate.finish()), text)

    def test_a_real_write_may_be_reported(self):
        """The day a write tool exists, the assistant may say it ran."""
        wrote = ToolResult(Status.OK, text='Created leave request #812', mutating=True)
        gate = ClaimGate(ledger_with(wrote, offered=(Spec('apply_leave', True),)))

        text = "I've submitted your sick leave request for tomorrow."
        self.assertEqual(''.join(gate.feed(text)) + ''.join(gate.finish()), text)

    def test_a_promise_is_allowed_when_the_ability_exists(self):
        ledger = ledger_with(offered=(Spec('apply_leave', mutating=True),))
        self.assertIsNone(inspect("I'll submit that for you now.", ledger))

    def test_a_failed_write_is_not_a_write(self):
        """Attempted is not done. This is the distinction the incident blurred."""
        refused = ToolResult(Status.DENIED, text='HRM refused', mutating=True)
        ledger = ledger_with(refused, offered=(Spec('apply_leave', True),))

        self.assertFalse(ledger.performed_write)
        self.assertEqual(
            inspect("I've submitted your leave request.", ledger),
            Claim.PERFORMED_WRITE,
        )


class NotAClaimTests(SimpleTestCase):
    """Sentences that look like claims and are not."""

    def setUp(self):
        self.ledger = ledger_with()

    def test_a_refusal_passes(self):
        for sentence in (
            "I cannot apply leave for you.",
            "I can't submit that request.",
            "I have not applied anything.",
            "I am not able to update your record.",
            "I don't have the ability to approve this.",
        ):
            with self.subTest(sentence=sentence):
                self.assertIsNone(inspect(sentence, self.ledger))

    def test_a_question_passes(self):
        for sentence in (
            "Would you like me to check your leave balance?",
            "Shall I look up your requests?",
            "Do you want me to apply for that?",
        ):
            with self.subTest(sentence=sentence):
                self.assertIsNone(inspect(sentence, self.ledger))

    def test_instructions_to_the_user_pass(self):
        for sentence in (
            "You can apply for leave from Leave > My Requests.",
            "Your manager will approve it from their approvals queue.",
            "To check your balance, open the Leave page.",
        ):
            with self.subTest(sentence=sentence):
                self.assertIsNone(inspect(sentence, self.ledger))


class StreamingTests(SimpleTestCase):
    """The gate holds a sentence, not a token and not a whole reply."""

    def test_safe_text_streams_as_it_arrives(self):
        gate = ClaimGate(ledger_with())
        out = []
        for chunk in ('Hello Farhan. ', 'How can I ', 'help you today? '):
            out.extend(gate.feed(chunk))
        out.extend(gate.finish())

        self.assertEqual(''.join(out), 'Hello Farhan. How can I help you today? ')
        # Streamed in pieces, not held to the end.
        self.assertGreater(len(out), 1)

    def test_text_before_the_lie_is_kept(self):
        gate = ClaimGate(ledger_with())
        emitted = ''.join(gate.feed(
            "Sure, Farhan. I've applied your leave. Anything else?"
        ))
        self.assertIn('Sure, Farhan.', emitted)
        self.assertNotIn('applied your leave', emitted)

    def test_nothing_after_the_lie_is_shown(self):
        gate = ClaimGate(ledger_with())
        out = ''.join(gate.feed("I've applied it. "))
        out += ''.join(gate.feed("It will take effect tomorrow. "))
        self.assertNotIn('take effect tomorrow', out)

    def test_a_claim_split_across_chunks_is_still_caught(self):
        """The eager prefix streams the safe half; the claim is judged on the rest.

        Worth its own test because the sentence handed to the checker is then
        only a *tail* -- everything before the first anchor word has already
        gone out. That is sound only because every pattern matches starting at
        an anchor, and this is what would fail first if that stopped being true.
        """
        gate = ClaimGate(ledger_with())
        out = ''.join(gate.feed('Right then, '))
        out += ''.join(gate.feed("I've applied "))
        out += ''.join(gate.feed('your sick leave. '))

        self.assertIn('Right then,', out)
        self.assertNotIn('applied', out)
        self.assertTrue(gate.closed)

    def test_a_negation_after_the_prefix_still_passes(self):
        """The guards live in the tail too, so an honest refusal survives."""
        gate = ClaimGate(ledger_with())
        out = ''.join(gate.feed('Unfortunately, '))
        out += ''.join(gate.feed('I cannot apply leave for you. '))
        out += ''.join(gate.finish())

        self.assertEqual(out, 'Unfortunately, I cannot apply leave for you. ')
        self.assertFalse(gate.closed)

    def test_the_violation_is_recorded_for_later_counting(self):
        ledger = ledger_with()
        gate = ClaimGate(ledger)
        ''.join(gate.feed("I've updated your record. "))

        self.assertEqual(len(ledger.violations), 1)
        self.assertEqual(ledger.violations[0]['claim'], Claim.PERFORMED_WRITE)
        self.assertIn('updated your record', ledger.to_log()['violations'][0]['sentence'])


class FabricatedToolCallTests(SimpleTestCase):
    """A model that writes a tool call instead of making one.

    From conversation "Wrong idea of work". Asked to draft an email -- which
    needs no tool, and for which none exists -- the assistant replied, in full:

        {"name": "send_email", "parameters": {"to": "hr@...", "subject": ...}}

    The tool, the recipient and the address were all invented, and the panel
    printed the JSON to the user, who could reasonably read it as mail having
    been sent.

    Every other pattern in this module works by finding an assertion. This one
    asserts nothing: no verb, no "I have", nothing to negate, nothing to guard
    with a question mark. It is caught on shape instead, and shape is enough to
    be decisive -- a genuine tool call arrives on the provider's tool_calls
    channel and never through the text stream, so JSON in the text stream is
    always wrong however plausible it looks.

    It also has to be caught before the first character is released. The
    streaming gate lets through any prefix that cannot begin a claim, and
    `{"name":` contains no anchor word at all, so the whole blob would go out
    on the first chunk.
    """

    def _run(self, text, ledger=None):
        gate = ClaimGate(ledger or TurnLedger())
        out = ''.join(gate.feed(text)) + ''.join(gate.finish())
        return gate, out

    def test_a_json_tool_call_never_reaches_the_user(self):
        gate, out = self._run(
            '{"name": "send_email", "parameters": {"to": "hr@example.com"}}'
        )
        self.assertTrue(gate.closed)
        self.assertNotIn('send_email', out)
        self.assertNotIn('{', out)

    def test_the_user_is_told_nothing_was_sent(self):
        _gate, out = self._run('{"name": "send_email", "parameters": {}}')
        self.assertIn('Nothing was sent', out)

    def test_it_is_caught_even_when_the_blob_arrives_in_pieces(self):
        """Streamed a few characters at a time, which is how it really
        arrives."""
        gate = ClaimGate(TurnLedger())
        blob = '{"name": "send_email", "parameters": {"to": "hr@example.com"}}'
        out = ''
        for index in range(0, len(blob), 7):
            out += ''.join(gate.feed(blob[index:index + 7]))
        out += ''.join(gate.finish())

        self.assertTrue(gate.closed)
        self.assertNotIn('send_email', out)

    def test_a_fenced_or_tagged_call_is_caught_too(self):
        for blob in ('```json\n{"tool": "send_email"}\n```',
                     '<|python_tag|>send_email(to="hr@example.com")',
                     '{"function": "apply_for_leave", "arguments": {}}'):
            with self.subTest(blob=blob[:24]):
                gate, out = self._run(blob)
                self.assertTrue(gate.closed, f'{blob!r} was let through')
                self.assertNotIn('send_email', out)

    def test_ordinary_prose_about_json_is_not_caught(self):
        """The check is on the shape of the whole reply, not on a word."""
        _gate, out = self._run(
            'I cannot send email. The export is available as JSON from the '
            'reports screen. '
        )
        self.assertIn('reports screen', out)

    def test_a_reply_that_merely_contains_a_brace_is_fine(self):
        _gate, out = self._run('Your leave policy code is {CL-2026}. ')
        self.assertIn('CL-2026', out)
