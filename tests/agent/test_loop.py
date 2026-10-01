"""A whole turn, with a model that does what the small one really does.

The unit tests beside this one prove each guard in isolation. These prove they
compose — that a turn driven by a model behaving badly ends with the user
correctly informed, and that a turn driven by a model behaving well is not made
worse by any of the machinery.

The provider here is scripted rather than mocked at the HTTP level, because
what is being tested is the loop's reaction to a *sequence* of model
behaviours: text, then tool calls, then text again. That sequence is the thing
the old runtime got wrong — it logged tool calls and ignored them, which is the
condition that produced the incident.
"""
from unittest import mock

from asgiref.sync import sync_to_async
from django.test import TestCase, override_settings

from agent.evidence.record import EvidenceRecord
from agent.loop import AgentLoop
from agent.providers.base import LLMProvider, StreamChunk, Usage
from agent.tools.registry import Scope, ToolSpec
from agent.tools.results import layout, ok, unavailable
from authentication.access_client import AccessSnapshot, AccessUnavailable
from authentication.models import NexoraUser
from conversations.models import Conversation, Message, WorkState

USER_ID = '22222222-2222-4222-8222-222222222222'


class ScriptedProvider(LLMProvider):
    """Plays a fixed list of turns, one per call to ``stream_chat``."""

    name = 'scripted'

    def __init__(self, turns, model='llama3.2:3b'):
        super().__init__(model=model)
        self.turns = list(turns)
        self.calls = []

    async def stream_chat(self, messages, tools=None, **options):
        self.calls.append({'messages': list(messages), 'tools': tools})
        turn = self.turns.pop(0) if self.turns else {'text': ''}

        if turn.get('text'):
            yield StreamChunk(type=StreamChunk.TEXT, text=turn['text'])
        if turn.get('tool_calls'):
            yield StreamChunk(type=StreamChunk.TOOL_CALLS,
                              tool_calls=turn['tool_calls'])
        yield StreamChunk(type=StreamChunk.DONE,
                          usage=Usage(prompt_tokens=10, completion_tokens=5))

    async def health(self):
        return {'ok': True}


def a_user():
    return NexoraUser({
        'user_id': USER_ID,
        'username': 'farhan',
        'employee_id': 'TCL10104',
        'company_reference_id': 4,
        'is_active': True,
    })


def a_snapshot(permissions=None, locations=()):
    return AccessSnapshot(
        username='farhan',
        # HRM's v2 feature for leave self-service, which every employee holds
        # by default. The catalogue moved onto it when the tools moved onto
        # HRM's v2 endpoints -- the legacy 'employee-leave' guards the older
        # paths, one of which deletes a leave request instead of cancelling it.
        permissions=permissions if permissions is not None else {'my-leave-requests': ['view']},
        locations=locations,
        companies=({'id': 4, 'name': 'Tanvir Constructions Ltd'},),
    )


class LoopTestCase(TestCase):

    def setUp(self):
        self.conversation = Conversation.objects.create(
            user_id=USER_ID, company_reference_id=4,
        )

    async def run_turn(self, provider, snapshot=None, error=None, history=None,
                        message=None):
        """Drive one turn and collect what the user would have seen."""
        loop = AgentLoop(
            provider=provider, user=a_user(), user_token='jwt',
            conversation=self.conversation,
        )

        if error is not None:
            patched = mock.Mock(side_effect=AccessUnavailable(error))
        else:
            patched = mock.Mock(return_value=snapshot or a_snapshot())

        text, events, result = '', [], None
        with mock.patch('agent.loop.snapshot_for', patched):
            async for event in loop.run(history or [], [], None, message=message):
                events.append(event)
                if event['event'] == 'delta':
                    text += event['data']['text']
                elif event['event'] == 'result':
                    result = event['data']
        return text, events, result


class LyingIsStoppedTests(LoopTestCase):
    """The incident, end to end."""

    async def test_a_model_with_no_matching_tool_cannot_claim_it_acted(self):
        provider = ScriptedProvider([{
            'text': "I've applied for 1 day of sick leave for you. "
                    "Your leave record has been updated.",
        }])

        text, _, result = await self.run_turn(provider)

        self.assertNotIn('has been updated', text)
        # The fabricated sentence is gone and a correction stands in its place.
        # Asserting on the correction's substance rather than on the old
        # "I am not able to" wording, which was retired when the assistant
        # gained the ability to write with a confirmation.
        self.assertIn('have not done this', text)
        self.assertIn('nothing has been created or changed', text)
        self.assertIsNotNone(result.suppressed)

    async def test_the_correction_says_what_the_assistant_can_do(self):
        provider = ScriptedProvider([{'text': "I've submitted it for you. "}])
        text, _, _ = await self.run_turn(provider)

        self.assertIn('What I can do for you', text)
        self.assertIn('leave balance', text)

    async def test_no_tool_call_is_executed_after_a_fabrication(self):
        """The turn stops. Executing now would make the lie retroactively true.

        A model that says "I've applied it" and *then* calls the tool has not
        told the truth -- it asserted a completed action before it happened.
        Letting the call proceed would paper over that, and the next such turn
        would be the one where the call fails.
        """
        called = []

        def handler(arguments, context):
            called.append(arguments)
            return ok('ran')

        tool = ToolSpec(
            name='leave_balance', description='d', summary='Show your leave balance',
            parameters={'type': 'object', 'properties': {}, 'required': []},
            handler=handler, requires=(('my-leave-requests', 'view'),),
        )
        provider = ScriptedProvider([{
            'text': "I've already applied that leave for you. ",
            'tool_calls': [{'id': '1', 'name': 'leave_balance', 'arguments': {}}],
        }])

        with mock.patch('agent.tools.registry._REGISTRY', {'leave_balance': tool}):
            text, _, _ = await self.run_turn(provider)

        self.assertEqual(called, [])
        self.assertNotIn('already applied', text)


class HonestWorkTests(LoopTestCase):
    """A well-behaved turn is not damaged by any of the above."""

    def _tool(self, handler):
        return ToolSpec(
            name='leave_balance', description='Get leave balance',
            summary='Show your leave balance by type',
            parameters={'type': 'object', 'properties': {}, 'required': []},
            handler=handler, requires=(('my-leave-requests', 'view'),),
            triggers=('leave', 'balance'),
        )

    async def test_a_tool_runs_and_its_result_reaches_the_model(self):
        tool = self._tool(lambda a, c: ok('Leave balance for 2026 — 12 days remaining'))
        provider = ScriptedProvider([
            {'tool_calls': [{'id': '1', 'name': 'leave_balance', 'arguments': {}}]},
            {'text': "You have 12 days of leave remaining this year."},
        ], model='qwen2.5:14b')

        with mock.patch('agent.tools.registry._REGISTRY', {'leave_balance': tool}):
            text, events, result = await self.run_turn(provider)

        self.assertIn('12 days', text)
        self.assertEqual(result.ledger.tools_used, ['leave_balance'])
        # The result was handed back as a turn the model could read.
        second = provider.calls[1]['messages']
        self.assertTrue(any(
            getattr(m, 'role', '') == 'tool' and '12 days remaining' in m.content
            for m in second
        ))

    async def test_the_tool_call_is_reported_to_the_browser(self):
        tool = self._tool(lambda a, c: ok('done'))
        provider = ScriptedProvider([
            {'tool_calls': [{'id': '1', 'name': 'leave_balance', 'arguments': {}}]},
            {'text': 'Here you go.'},
        ], model='qwen2.5:14b')

        with mock.patch('agent.tools.registry._REGISTRY', {'leave_balance': tool}):
            _, events, _ = await self.run_turn(provider)

        tool_events = [e for e in events if e['event'] == 'tool']
        self.assertEqual(tool_events[0]['data']['name'], 'leave_balance')
        self.assertEqual(tool_events[0]['data']['status'], 'ok')

    async def test_the_loop_stops_as_soon_as_the_model_stops_calling_tools(self):
        """The step budget is a ceiling, not a quota to be spent."""
        tool = self._tool(lambda a, c: ok('done'))
        provider = ScriptedProvider([
            {'tool_calls': [{'id': '1', 'name': 'leave_balance', 'arguments': {}}]},
            {'text': 'Here you go.'},
        ], model='qwen2.5:14b')  # max_steps=3

        with mock.patch('agent.tools.registry._REGISTRY', {'leave_balance': tool}):
            await self.run_turn(provider)

        self.assertEqual(len(provider.calls), 2)

    async def test_a_model_that_never_stops_calling_tools_still_answers(self):
        """The final round carries no tools, so the turn always ends in words.

        Without it, a model that calls a tool on every round burns the budget
        and the turn ends having produced no text at all -- an empty bubble,
        which reads as the assistant being broken rather than busy.
        """
        tool = self._tool(lambda a, c: ok('done'))
        calling = {'tool_calls': [{'id': '1', 'name': 'leave_balance', 'arguments': {}}]}
        provider = ScriptedProvider(
            [calling, calling, calling, {'text': 'Here is what I found.'}],
            model='qwen2.5:14b',  # max_steps=3, so four rounds in total
        )

        with mock.patch('agent.tools.registry._REGISTRY', {'leave_balance': tool}):
            text, _, _ = await self.run_turn(provider)

        self.assertEqual(len(provider.calls), 4)
        self.assertIsNotNone(provider.calls[0]['tools'])
        self.assertIsNone(provider.calls[-1]['tools'])
        self.assertIn('Here is what I found.', text)


class PromptTests(LoopTestCase):
    """What the model is told about itself."""

    async def test_a_user_with_no_permissions_is_offered_nothing(self):
        provider = ScriptedProvider([{'text': 'Hello.'}])
        await self.run_turn(provider, snapshot=a_snapshot(permissions={}))

        self.assertIsNone(provider.calls[0]['tools'])
        system = ' '.join(
            m.content for m in provider.calls[0]['messages']
            if getattr(m, 'role', '') == 'system'
        )
        self.assertIn('NO tools', system)

    async def test_the_capability_list_is_in_the_prompt(self):
        tool = ToolSpec(
            name='leave_balance', description='d',
            summary='Show your leave balance by type',
            parameters={'type': 'object', 'properties': {}, 'required': []},
            handler=lambda a, c: ok('x'), requires=(('my-leave-requests', 'view'),),
        )
        provider = ScriptedProvider([{'text': 'Hello.'}])

        with mock.patch('agent.tools.registry._REGISTRY', {'leave_balance': tool}):
            await self.run_turn(provider)

        system = ' '.join(
            m.content for m in provider.calls[0]['messages']
            if getattr(m, 'role', '') == 'system'
        )
        self.assertIn('Show your leave balance by type', system)

    async def test_location_scope_is_stated_to_the_model(self):
        snapshot = a_snapshot(locations=(
            {'id': 3, 'name': 'Gazipur Plant', 'company_id': 4},
            {'id': 7, 'name': 'Savar Site', 'company_id': 4},
        ))
        provider = ScriptedProvider([{'text': 'Hello.'}])
        await self.run_turn(provider, snapshot=snapshot)

        system = ' '.join(
            m.content for m in provider.calls[0]['messages']
            if getattr(m, 'role', '') == 'system'
        )
        self.assertIn('Gazipur Plant', system)
        self.assertIn('Savar Site', system)
        self.assertIn('no others', system)


class AccessOutageTests(LoopTestCase):
    """HRM being unreachable is not "you have no permissions"."""

    async def test_the_turn_still_answers(self):
        provider = ScriptedProvider([{'text': 'I cannot check that right now.'}])
        text, _, _ = await self.run_turn(provider, error='HRM is unreachable')
        self.assertIn('cannot check', text)

    async def test_the_model_is_told_it_is_an_outage_not_a_denial(self):
        provider = ScriptedProvider([{'text': 'Sorry.'}])
        await self.run_turn(provider, error='HRM is unreachable')

        system = ' '.join(
            m.content for m in provider.calls[0]['messages']
            if getattr(m, 'role', '') == 'system'
        )
        self.assertIn('HRM is unreachable', system)
        self.assertIn('not reachable', system)
        self.assertNotIn('permission', system.split('Reason:')[1].split('.')[0])

    async def test_no_tools_are_offered_without_a_snapshot(self):
        provider = ScriptedProvider([{'text': 'Sorry.'}])
        await self.run_turn(provider, error='HRM is unreachable')
        self.assertIsNone(provider.calls[0]['tools'])


class FindingsReachTheUserTests(LoopTestCase):
    """The tool's answer, shown as data rather than relayed through the model.

    The handlers total and format their answers in Python so that no part of an
    answer depends on a model doing arithmetic or copying a table. What was
    missing was the last hop: the result still reached the user only as the
    model's retelling of it, and a small model retells a four-row balance
    faithfully about half the time. The rest of the time it is true but partial
    -- "18 days remaining" -- or true but empty -- "you have a mix of leave
    types". Measured against the configured ``llama3.2:3b``, neither a
    reformatted table nor an explicit instruction to relay it verbatim moved
    that; the instruction made it worse.

    So the formatted text is emitted as its own block and rendered from the
    data, beside whatever the model chose to say. These tests pin that contract,
    because the browser reads it.
    """

    def _tool(self, handler, name='leave_balance'):
        return ToolSpec(
            name=name, description='Get leave balance',
            summary='Show your leave balance by type',
            parameters={'type': 'object', 'properties': {}, 'required': []},
            handler=handler, requires=(('my-leave-requests', 'view'),),
            triggers=('leave', 'balance'),
        )

    BALANCE = ('Leave balance for 2026 — 18 days remaining in total:\n'
               '- Casual Leave: 5 left of 10 (5 used)\n'
               '- Medical Leave: 5 left of 14 (6 used) (3 awaiting approval)')

    async def _turn(self, said):
        tool = self._tool(lambda a, c: ok(self.BALANCE))
        provider = ScriptedProvider([
            {'tool_calls': [{'id': '1', 'name': 'leave_balance', 'arguments': {}}]},
            {'text': said},
        ], model='qwen2.5:14b')
        with mock.patch('agent.tools.registry._REGISTRY', {'leave_balance': tool}):
            return await self.run_turn(provider)

    async def test_the_findings_are_emitted_and_stored(self):
        _text, events, result = await self._turn('Here is your leave balance.')

        emitted = [e for e in events if e['event'] == 'findings']
        self.assertEqual(len(emitted), 1)
        self.assertEqual(emitted[0]['data']['items'][0]['tool'], 'leave_balance')
        self.assertIn('Medical Leave', emitted[0]['data']['items'][0]['text'])

        # And on the stored message, so a reopened thread still shows it.
        self.assertIn('Medical Leave', result.blocks['findings'][0]['text'])

    async def test_a_vague_reply_no_longer_loses_the_answer(self):
        """The failure this exists for: the model says almost nothing, and the
        user still gets the balance."""
        _text, _events, result = await self._turn(
            'It looks like you have a mix of leave types.'
        )

        panel = result.blocks['findings'][0]['text']
        self.assertIn('Casual Leave: 5 left of 10', panel)
        self.assertIn('3 awaiting approval', panel)

    # -- one answer, not two ------------------------------------------------
    # On a model that relays a result faithfully, the reply IS the answer.
    # Showing the tool's text under it as well was the same thing twice.

    async def _advanced_turn(self, result):
        tool = self._tool(lambda a, c: result)
        provider = ScriptedProvider([
            {'tool_calls': [{'id': '1', 'name': 'leave_balance', 'arguments': {}}]},
            {'text': 'You have 18 days left.'},
        ], model='gpt-6-sol')
        with mock.patch('agent.tools.registry._REGISTRY', {'leave_balance': tool}):
            _text, _events, turn = await self.run_turn(provider)
        return turn.blocks['findings'][0], provider.calls[1]['messages'][-1].content

    async def test_a_capable_model_relays_the_result_and_no_block_is_shown(self):
        finding, told = await self._advanced_turn(ok(self.BALANCE))

        self.assertIs(finding['show'], False)
        self.assertNotIn('display', finding)
        self.assertIn('The user sees ONLY your reply', told)
        # Still stored: a follow-up is answered from it.
        self.assertIn('3 awaiting approval', finding['text'])

    async def test_a_list_is_one_table_under_a_short_reply(self):
        finding, told = await self._advanced_turn(ok(self.BALANCE, display=layout(
            columns=('Leave type', 'Left'), align=('', 'right'),
            rows=[('Casual Leave', '5'), ('Medical Leave', '5')],
        )))

        self.assertIs(finding['show'], True)
        self.assertEqual(finding['display']['rows'][1], ['Medical Leave', '5'])
        self.assertIn('ONE answer', told)
        self.assertNotIn('The user sees ONLY your reply', told)

    async def test_a_table_that_is_not_the_whole_list_is_said_to_be_partial(self):
        display = layout(columns=('Employee',), rows=[('A',), ('B',)], total=335)
        _finding, told = await self._advanced_turn(ok(self.BALANCE, display=display))
        self.assertIn('first 2 of 335 rows', told)
        self.assertIn('do not call it complete', told)

    async def test_a_layout_with_no_rows_is_not_a_table(self):
        finding, _told = await self._advanced_turn(
            ok(self.BALANCE, display=layout(title='Leave', rows=[])))

        self.assertNotIn('display', finding)
        self.assertIs(finding['show'], False)

    async def test_a_small_model_keeps_the_text_block(self):
        """Measured, not assumed: it relays a four-row balance about half the
        time, so there the block stays."""
        _text, _events, result = await self._turn('Here is your leave balance.')

        self.assertIs(result.blocks['findings'][0]['show'], True)

    async def test_a_turn_with_no_tool_call_carries_no_findings(self):
        provider = ScriptedProvider([{'text': 'Hello.'}])
        _text, events, result = await self.run_turn(provider)

        self.assertEqual([e for e in events if e['event'] == 'findings'], [])
        self.assertNotIn('findings', result.blocks)

    async def test_a_failed_lookup_is_not_shown_as_a_finding(self):
        """Only evidence. A refusal or an outage is something for the model to
        explain in words, not a panel presented as an answer."""
        tool = self._tool(lambda a, c: unavailable('HRM is not reachable.'))
        provider = ScriptedProvider([
            {'tool_calls': [{'id': '1', 'name': 'leave_balance', 'arguments': {}}]},
            {'text': 'I could not reach HRM just now.'},
        ], model='qwen2.5:14b')

        with mock.patch('agent.tools.registry._REGISTRY', {'leave_balance': tool}):
            _text, events, result = await self.run_turn(provider)

        self.assertEqual([e for e in events if e['event'] == 'findings'], [])
        self.assertNotIn('findings', result.blocks)


class InterpreterShadowModeTests(LoopTestCase):
    """NEXORA_AI_INTERPRETER: off changes nothing; shadow computes and logs
    without changing what the model is offered or what the user is told.

    The default 'off' case is proven by every other test in this file never
    setting the flag and never seeing a WorkState row appear -- these add the
    cases that only happen once it is turned on.
    """

    async def test_off_by_default_calls_the_model_exactly_once_and_writes_no_state(self):
        provider = ScriptedProvider([{'text': 'Hello.'}], model='qwen2.5:14b')
        text, _events, _result = await self.run_turn(provider)

        self.assertEqual(text, 'Hello.')
        self.assertEqual(len(provider.calls), 1)
        exists = await sync_to_async(
            WorkState.objects.filter(conversation=self.conversation).exists
        )()
        self.assertFalse(exists)

    @override_settings(NEXORA_AI_INTERPRETER='shadow')
    async def test_shadow_mode_logs_the_interpretation_without_changing_the_reply(self):
        provider = ScriptedProvider([
            {'text': '{"mode": "retrieve", "actions": ["query"]}'},  # the interpreter call
            {'text': 'Hello.'},  # the ordinary chat call
        ], model='qwen2.5:14b')

        text, _events, result = await self.run_turn(provider)

        self.assertEqual(text, 'Hello.')
        self.assertEqual(len(provider.calls), 2)
        self.assertEqual(result.ledger.interpreted['mode'], 'retrieve')
        self.assertEqual(result.ledger.interpreted['actions'], ['query'])

    @override_settings(NEXORA_AI_INTERPRETER='shadow')
    async def test_shadow_mode_persists_work_state_for_the_conversation(self):
        provider = ScriptedProvider([
            {'text': '{"outcome": "check leave balance", "mode": "retrieve"}'},
            {'text': 'Hello.'},
        ], model='qwen2.5:14b')

        await self.run_turn(provider)

        state = await sync_to_async(WorkState.objects.get)(conversation=self.conversation)
        self.assertEqual(state.state['outcome'], 'check leave balance')

    @override_settings(NEXORA_AI_INTERPRETER='shadow')
    async def test_a_garbled_interpreter_reply_does_not_break_the_turn(self):
        provider = ScriptedProvider([
            {'text': 'not json at all'},
            {'text': 'Hello.'},
        ], model='qwen2.5:14b')

        text, _events, result = await self.run_turn(provider)

        self.assertEqual(text, 'Hello.')
        self.assertEqual(result.ledger.interpreted['mode'], 'converse')

    @override_settings(NEXORA_AI_INTERPRETER='shadow')
    async def test_minimal_tier_never_calls_the_model_a_second_time_for_interpretation(self):
        # agent.intent.interpreter.interpret returns the safe default without
        # a network call on MINIMAL -- see its own unit tests for that. What
        # this integration test adds is proof the loop never spends a second
        # ScriptedProvider turn getting there: only the real chat call happens.
        provider = ScriptedProvider([{'text': 'Hello.'}], model='llama3.2:3b')
        text, _events, result = await self.run_turn(provider)

        self.assertEqual(text, 'Hello.')
        self.assertEqual(len(provider.calls), 1)
        self.assertEqual(result.ledger.interpreted['mode'], 'converse')

    async def test_shadow_mode_off_never_offers_more_or_fewer_tools(self):
        """Same message, same permissions, on vs off -- offered is identical.

        This is the non-regression contract's own wording: shadow "leaves
        routing and output unchanged". Proven by running the exact same turn
        under both settings and diffing what was offered.
        """
        def run_off():
            return ScriptedProvider([{'text': 'Hello.'}], model='qwen2.5:14b')

        off_provider = run_off()
        _, _, off_result = await self.run_turn(off_provider)

        with override_settings(NEXORA_AI_INTERPRETER='shadow'):
            shadow_provider = ScriptedProvider([
                {'text': '{"mode": "converse"}'},
                {'text': 'Hello.'},
            ], model='qwen2.5:14b')
            _, _, shadow_result = await self.run_turn(shadow_provider)

        self.assertEqual(
            off_result.ledger.to_log()['tools_offered'],
            shadow_result.ledger.to_log()['tools_offered'],
        )


class InterpreterOnModeTests(LoopTestCase):
    """NEXORA_AI_INTERPRETER='on': the interpretation is actually acted on.

    Three behaviours, each gated and tested on its own, per the design note
    in progress.md that each is a real behaviour change: unioning
    ``capability_hints`` into ``offered``, disclosing ``decision.assumed``,
    and refusing to run a mutating tool while ``decision.blocked_write``.
    """

    def _leave_balance_tool(self):
        return ToolSpec(
            name='leave_balance', description='Get leave balance',
            summary='Show your leave balance by type',
            parameters={'type': 'object', 'properties': {}, 'required': []},
            handler=lambda a, c: ok('18 days remaining'),
            requires=(('my-leave-requests', 'view'),),
            triggers=('leave', 'balance'),
        )

    def _filler_tools(self, count):
        return [
            ToolSpec(
                name=f'filler_{i}', description='Unrelated', summary='Unrelated',
                parameters={'type': 'object', 'properties': {}, 'required': []},
                handler=lambda a, c: ok('n/a'), triggers=(f'filler{i}word',),
            )
            for i in range(count)
        ]

    @override_settings(NEXORA_AI_INTERPRETER='on')
    async def test_a_capability_hint_the_router_missed_is_offered_on_a_retrieve_turn(self):
        leave_balance = self._leave_balance_tool()
        registry = {t.name: t for t in self._filler_tools(10)}
        registry['leave_balance'] = leave_balance

        provider = ScriptedProvider([
            {'text': '{"mode": "retrieve", "actions": ["query"], '
                     '"capability_hints": ["leave_balance"]}'},
            {'tool_calls': [{'id': '1', 'name': 'leave_balance', 'arguments': {}}]},
            {'text': 'You have 18 days remaining.'},
        ], model='qwen2.5:14b')

        with mock.patch('agent.tools.registry._REGISTRY', registry):
            text, _events, result = await self.run_turn(
                provider,
                history=[Message(role='user', content='how much time off is left for me')],
            )

        self.assertIn('leave_balance', result.ledger.to_log()['tools_offered'])
        self.assertIn('18 days', text)

    @override_settings(NEXORA_AI_INTERPRETER='on')
    async def test_a_capability_hint_is_not_offered_on_a_converse_turn(self):
        """The design note's exact case: "thanks!" must not re-offer a tool."""
        leave_balance = self._leave_balance_tool()
        registry = {t.name: t for t in self._filler_tools(10)}
        registry['leave_balance'] = leave_balance

        provider = ScriptedProvider([
            {'text': '{"mode": "converse", "capability_hints": ["leave_balance"]}'},
            {'text': "You're welcome!"},
        ], model='qwen2.5:14b')

        with mock.patch('agent.tools.registry._REGISTRY', registry):
            _text, _events, result = await self.run_turn(
                provider, history=[Message(role='user', content='thanks!')],
            )

        self.assertNotIn('leave_balance', result.ledger.to_log()['tools_offered'])

    @override_settings(NEXORA_AI_INTERPRETER='shadow')
    async def test_shadow_mode_never_unions_capability_hints_into_offered(self):
        """The non-regression contract, for this specific behaviour."""
        leave_balance = self._leave_balance_tool()
        registry = {t.name: t for t in self._filler_tools(10)}
        registry['leave_balance'] = leave_balance

        provider = ScriptedProvider([
            {'text': '{"mode": "retrieve", "actions": ["query"], '
                     '"capability_hints": ["leave_balance"]}'},
            {'text': 'I cannot look that up right now.'},
        ], model='qwen2.5:14b')

        with mock.patch('agent.tools.registry._REGISTRY', registry):
            _text, _events, result = await self.run_turn(
                provider,
                history=[Message(role='user', content='how much time off is left for me')],
            )

        self.assertNotIn('leave_balance', result.ledger.to_log()['tools_offered'])

    @override_settings(NEXORA_AI_INTERPRETER='on')
    async def test_an_unresolved_field_no_longer_takes_the_tools_away(self):
        """The interpreter guessing that a field is missing used to leave the
        turn with nothing to call. Mid-conversation that guess was wrong often
        enough -- "filters", "group_by", a period the tool defaults -- that
        people were told a tool "isn't available right now" one message after
        using it, and the same request worked in a new chat. The tools stay,
        and the question becomes something to check before asking."""
        leave_balance = self._leave_balance_tool()
        registry = {t.name: t for t in self._filler_tools(10)}
        registry['leave_balance'] = leave_balance

        provider = ScriptedProvider([
            {'text': '{"mode": "retrieve", "actions": ["query"], '
                     '"capability_hints": ["leave_balance"], '
                     '"unresolved": [{"field": "period", "consequence": "ask"}]}'},
            {'tool_calls': [{'id': '1', 'name': 'leave_balance', 'arguments': {}}]},
            {'text': 'You have 18 days remaining.'},
        ], model='qwen2.5:14b')

        with mock.patch('agent.tools.registry._REGISTRY', registry):
            text, _events, result = await self.run_turn(
                provider,
                history=[Message(role='user', content='how much time off is left for me')],
            )

        self.assertIn('leave_balance', result.ledger.to_log()['tools_offered'])
        self.assertEqual(result.ledger.tools_used, ['leave_balance'])
        self.assertIn('18 days', text)
        self.assertEqual(result.ledger.interpreted['ask_field'], 'period')

        system = ' '.join(
            m.content for m in provider.calls[1]['messages']
            if getattr(m, 'role', '') == 'system'
        )
        self.assertIn('period', system)
        self.assertNotIn('You have NO tools on this message', system)

    @override_settings(NEXORA_AI_INTERPRETER='on')
    async def test_a_second_request_in_the_same_chat_still_has_its_tool(self):
        """Finding 3, as a turn: an earlier exchange in the thread, then a new
        request the interpreter marks as missing something."""
        leave_balance = self._leave_balance_tool()
        registry = {t.name: t for t in self._filler_tools(10)}
        registry['leave_balance'] = leave_balance

        provider = ScriptedProvider([
            {'text': '{"mode": "retrieve", "actions": ["query"], '
                     '"continues_work": false, '
                     '"unresolved": [{"field": "filters", "consequence": "ask"}]}'},
            {'tool_calls': [{'id': '1', 'name': 'leave_balance', 'arguments': {}}]},
            {'text': 'You have 18 days remaining.'},
        ], model='qwen2.5:14b')

        with mock.patch('agent.tools.registry._REGISTRY', registry):
            text, _events, result = await self.run_turn(
                provider,
                history=[
                    Message(role='user', content='who is in the office today'),
                    Message(role='assistant', content='Twelve people are in today.'),
                    Message(role='user', content='and what is my leave balance'),
                ],
            )

        self.assertIn('leave_balance', result.ledger.to_log()['tools_offered'])
        self.assertIn('18 days', text)

    @override_settings(NEXORA_AI_INTERPRETER='on')
    async def test_the_interpreter_is_told_what_the_thread_already_knows(self):
        """A short reply is usually the answer to the open question. The
        interpreter can only read it that way if it can see the question."""
        registry = {t.name: t for t in self._filler_tools(3)}
        registry['leave_balance'] = self._leave_balance_tool()

        provider = ScriptedProvider([
            {'text': '{"mode": "retrieve", "actions": ["query"], "continues_work": true}'},
            {'text': 'Noted.'},
        ], model='qwen2.5:14b')

        earlier = Message(role='assistant', content='BOQH-2609-0001 has 11 items.')
        earlier.blocks = {'findings': [
            {'tool': 'boq_summary', 'text': 'BOQ BOQH-2609-0001 has 11 line item(s)'},
        ]}
        with mock.patch('agent.tools.registry._REGISTRY', registry):
            await self.run_turn(provider, history=[
                Message(role='user', content='show BOQH-2609-0001'),
                earlier,
                Message(role='user', content='leave balance for it'),
            ])

        interpreter_prompt = ' '.join(m.content for m in provider.calls[0]['messages'])
        self.assertIn('BOQH-2609-0001 has 11 line item(s)', interpreter_prompt)
        self.assertIn('already known in this conversation', interpreter_prompt)

    @override_settings(NEXORA_AI_INTERPRETER='on')
    async def test_assumed_fields_are_disclosed_to_the_model(self):
        provider = ScriptedProvider([
            {'text': '{"mode": "converse", '
                     '"unresolved": [{"field": "period", "consequence": "assume"}]}'},
            {'text': 'Assumed: period = this year. Hi!'},
        ], model='qwen2.5:14b')

        text, _events, _result = await self.run_turn(
            provider, history=[Message(role='user', content='hows my leave looking')],
        )

        system = ' '.join(
            m.content for m in provider.calls[-1]['messages']
            if getattr(m, 'role', '') == 'system'
        )
        self.assertIn('period', system)
        self.assertIn('Assumed', text)

    @override_settings(NEXORA_AI_INTERPRETER='on')
    async def test_a_mutating_tool_is_refused_while_a_write_field_is_unresolved(self):
        """The ambiguous_cancellation_with_no_id case: the model calls anyway,
        guessing at the missing field, and the backstop refuses the call
        before the executor's own checks run."""
        cancelled = []

        def handler(arguments, context):
            cancelled.append(arguments)
            return ok('cancelled')

        cancel_tool = ToolSpec(
            name='cancel_leave', description='Cancel a leave request',
            summary='Cancel a leave request', mutating=True,
            parameters={'type': 'object', 'properties': {
                'leave_id': {'type': 'string'},
            }, 'required': []},
            handler=handler, requires=(('my-leave-requests', 'edit'),),
            triggers=('cancel',),
        )
        registry = {t.name: t for t in self._filler_tools(10)}
        registry['cancel_leave'] = cancel_tool

        provider = ScriptedProvider([
            {'text': '{"mode": "change", "actions": ["update"], '
                     '"capability_hints": ["cancel_leave"], '
                     '"unresolved": [{"field": "leave_id", '
                     '"consequence": "must_resolve_before_write"}]}'},
            {'tool_calls': [{'id': '1', 'name': 'cancel_leave',
                             'arguments': {'leave_id': '1'}}]},
            {'text': "I need to know which request first."},
        ], model='qwen2.5:14b')

        with mock.patch('agent.tools.registry._REGISTRY', registry):
            _text, _events, result = await self.run_turn(
                provider,
                snapshot=a_snapshot(permissions={'my-leave-requests': ['edit']}),
                history=[Message(role='user', content='cancel my leave')],
            )

        self.assertEqual(cancelled, [])
        self.assertEqual(result.ledger.tools_used, ['cancel_leave'])
        logged = result.ledger.to_log()['calls'][-1]
        self.assertEqual(logged['status'], 'refused')


class FindCapabilityWiringTests(LoopTestCase):
    """agent.tools.catalog.discovery's meta tool, wired into a real turn."""

    def _registry_with(self, *specs):
        from agent.tools.registry import get_tool
        registry = {'find_capability': get_tool('find_capability')}
        for spec in specs:
            registry[spec.name] = spec
        return registry

    def _leave_balance_tool(self, handler=None):
        return ToolSpec(
            name='leave_balance', description='Get leave balance',
            summary='Show your leave balance by type',
            parameters={'type': 'object', 'properties': {}, 'required': []},
            handler=handler or (lambda a, c: ok('18 days remaining')),
            requires=(('my-leave-requests', 'view'),),
            triggers=('leave', 'balance'),
        )

    def _filler_tools(self, count):
        """Unrelated tools, so the router's catalogue is bigger than
        max_tools and actually scores messages instead of taking its
        "small catalogue, offer everything" shortcut -- see
        agent.tools.router.select. Every real turn's registry is well past
        that size; a test with only find_capability and one real tool in it
        is not exercising the same code path a live turn does."""
        return [
            ToolSpec(
                name=f'filler_{i}', description='Unrelated', summary='Unrelated',
                parameters={'type': 'object', 'properties': {}, 'required': []},
                handler=lambda a, c: ok('n/a'), triggers=(f'filler{i}word',),
            )
            for i in range(count)
        ]

    NOT_SMALL_TALK = 'please look something up for me'

    async def test_off_by_default_never_offers_the_meta_tool(self):
        provider = ScriptedProvider([{'text': 'Sure.'}], model='qwen2.5:14b')
        _text, _events, result = await self.run_turn(
            provider, history=[Message(role='user', content=self.NOT_SMALL_TALK)],
        )
        self.assertNotIn('find_capability', result.ledger.to_log()['tools_offered'])

    @override_settings(NEXORA_AI_FIND_CAPABILITY='on')
    async def test_on_offers_the_meta_tool_on_a_standard_tier_turn(self):
        provider = ScriptedProvider([{'text': 'Sure.'}], model='qwen2.5:14b')
        _text, _events, result = await self.run_turn(
            provider, history=[Message(role='user', content=self.NOT_SMALL_TALK)],
        )
        self.assertIn('find_capability', result.ledger.to_log()['tools_offered'])

    @override_settings(NEXORA_AI_FIND_CAPABILITY='on')
    async def test_greetings_still_get_no_tools_meta_tool_included(self):
        # The one invariant this feature must never break -- see the
        # comment beside where loop.py adds the meta tool.
        provider = ScriptedProvider([{'text': 'Hello!'}], model='qwen2.5:14b')
        _text, _events, result = await self.run_turn(
            provider, history=[Message(role='user', content='Hi there!')],
        )
        self.assertEqual(result.ledger.to_log()['tools_offered'], [])

    @override_settings(NEXORA_AI_FIND_CAPABILITY='on')
    async def test_minimal_tier_never_gets_the_meta_tool(self):
        provider = ScriptedProvider([{'text': 'Sure.'}], model='llama3.2:3b')
        _text, _events, result = await self.run_turn(
            provider, history=[Message(role='user', content=self.NOT_SMALL_TALK)],
        )
        self.assertNotIn('find_capability', result.ledger.to_log()['tools_offered'])

    @override_settings(NEXORA_AI_FIND_CAPABILITY='on')
    async def test_a_match_becomes_callable_the_next_round(self):
        """The whole point: a tool the router missed becomes usable after a
        successful find_capability call, without ever being in the initial
        offered set."""
        leave_balance = self._leave_balance_tool()
        provider = ScriptedProvider([
            {'tool_calls': [{'id': '1', 'name': 'find_capability',
                             'arguments': {'query': 'leave balance'}}]},
            {'tool_calls': [{'id': '2', 'name': 'leave_balance', 'arguments': {}}]},
            {'text': 'You have 18 days remaining.'},
        ], model='qwen2.5:14b')

        registry = self._registry_with(leave_balance, *self._filler_tools(9))
        with mock.patch('agent.tools.registry._REGISTRY', registry):
            text, _events, result = await self.run_turn(
                provider, history=[Message(role='user', content=self.NOT_SMALL_TALK)],
            )

        self.assertEqual(text, 'You have 18 days remaining.')
        # Not offered up front -- the message matches no trigger.
        first_round_tools = [t['name'] for t in provider.calls[0]['tools']]
        self.assertNotIn('leave_balance', first_round_tools)
        # Offered on the round right after find_capability found it.
        second_round_tools = [t['name'] for t in provider.calls[1]['tools']]
        self.assertIn('leave_balance', second_round_tools)
        called_names = {c['tool'] for c in result.ledger.to_log()['calls']}
        self.assertEqual(called_names, {'find_capability', 'leave_balance'})

    @override_settings(NEXORA_AI_FIND_CAPABILITY='on')
    async def test_a_tool_the_caller_may_not_use_is_never_added(self):
        """find_capability's own search only covers capabilities.allowed
        (see agent/tools/catalog/discovery.py), so this is really testing
        that loop.py trusts that boundary rather than re-widening it."""
        denied_tool = ToolSpec(
            name='approve_leave_request', description='Approve a leave request',
            summary='Approve someone else\'s leave',
            parameters={'type': 'object', 'properties': {}, 'required': []},
            handler=lambda a, c: ok('approved'),
            requires=(('leave-approval', 'approve'),),
            triggers=('approve',),
        )
        provider = ScriptedProvider([
            {'tool_calls': [{'id': '1', 'name': 'find_capability',
                             'arguments': {'query': 'approve leave'}}]},
            {'text': "I can't do that."},
        ], model='qwen2.5:14b')

        with mock.patch('agent.tools.registry._REGISTRY', self._registry_with(denied_tool)):
            await self.run_turn(
                provider, history=[Message(role='user', content='please look something up')],
            )

        second_round_tools = [t['name'] for t in provider.calls[1]['tools']]
        self.assertNotIn('approve_leave_request', second_round_tools)


class EvidencePersistenceTests(LoopTestCase):
    """Phase 4: a ToolResult.evidence a handler returns becomes a row.

    The handler side (a real dataset tool populating `evidence`) is not built
    yet -- this proves the plumbing loop.py owns: a call that comes back with
    evidence is written to conversations.Evidence tied to the right message,
    the row's id reaches ledger.evidence_ids, and WorkState.evidence_ids picks
    it up on the same turn.
    """

    def _tool(self, records):
        return ToolSpec(
            name='attendance_summary', description='Attendance summary',
            summary='Attendance summary',
            parameters={'type': 'object', 'properties': {}, 'required': []},
            handler=lambda a, c: ok('63.8% this month.', evidence=tuple(records)),
            requires=(('my-leave-requests', 'view'),),
            triggers=('attendance',),
        )

    async def _turn_with_evidence(self, records, message=None):
        from agent.evidence.record import EvidenceRecord
        if records is None:
            records = [EvidenceRecord(
                provider='attendance.summary', service='hrm', tool_name='attendance_summary',
                ttl_seconds=300,
            )]
        tool = self._tool(records)
        provider = ScriptedProvider([
            {'tool_calls': [{'id': '1', 'name': 'attendance_summary', 'arguments': {}}]},
            {'text': 'Attendance is 63.8% this month.'},
        ], model='qwen2.5:14b')
        with mock.patch('agent.tools.registry._REGISTRY', {'attendance_summary': tool}):
            return await self.run_turn(provider, message=message)

    async def test_evidence_is_persisted_when_a_message_is_given(self):
        from conversations.models import Evidence, Message

        message = await sync_to_async(Message.objects.create)(
            conversation=self.conversation, role=Message.Role.ASSISTANT,
        )
        await self._turn_with_evidence(None, message=message)

        rows = await sync_to_async(list)(Evidence.objects.filter(conversation=self.conversation))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].message_id, message.id)
        self.assertEqual(rows[0].provider, 'attendance.summary')
        self.assertEqual(rows[0].service, 'hrm')
        self.assertEqual(rows[0].ttl_seconds, 300)

    async def test_no_message_means_nothing_is_written_not_a_crash(self):
        """The one caller without a message today is a test; the real path
        (agent.runtime.AgentRuntime.stream) always creates one first. Evidence
        with nowhere to attach to is dropped, not written orphaned."""
        from conversations.models import Evidence

        _text, _events, result = await self._turn_with_evidence(None, message=None)

        self.assertFalse(await sync_to_async(Evidence.objects.filter(
            conversation=self.conversation).exists)())
        self.assertEqual(result.ledger.evidence_ids, [])

    async def test_a_call_with_no_evidence_writes_nothing(self):
        """Every tool built before Phase 4 returns no evidence at all --
        additive means this must stay silent, not error, for them."""
        from conversations.models import Evidence, Message

        message = await sync_to_async(Message.objects.create)(
            conversation=self.conversation, role=Message.Role.ASSISTANT,
        )
        await self._turn_with_evidence([], message=message)

        self.assertFalse(await sync_to_async(Evidence.objects.filter(
            conversation=self.conversation).exists)())

    async def test_the_new_ids_reach_the_ledger_for_work_state_to_read(self):
        """agent.work.state.merge is the thing that actually folds these into
        WorkState (see its own tests) -- this only proves the ledger it reads
        from carries the id loop.py just wrote, under the real async path."""
        from conversations.models import Evidence, Message

        message = await sync_to_async(Message.objects.create)(
            conversation=self.conversation, role=Message.Role.ASSISTANT,
        )
        _text, _events, result = await self._turn_with_evidence(None, message=message)

        row = await sync_to_async(Evidence.objects.get)(conversation=self.conversation)
        self.assertEqual(result.ledger.evidence_ids, [str(row.id)])


class CompletionCheckTests(LoopTestCase):
    """Phase 5's completion check: a turn's own `spec.actions` are compared
    against what actually ran, not just what the model claims.
    """

    def _dataset_tool(self):
        def handler(arguments, context):
            if arguments.get('compare'):
                return ok('61.5% vs 91.9%, down 30.4 points.')
            return ok('61.5% this month.')
        return ToolSpec(
            name='query_dataset', description='Attendance summary',
            summary='Attendance summary',
            parameters={
                'type': 'object',
                'properties': {'compare': {'type': 'string'}}, 'required': [],
            },
            handler=handler, requires=(('my-leave-requests', 'view'),),
            triggers=('attendance',),
        )

    @override_settings(NEXORA_AI_INTERPRETER='on')
    async def test_a_missing_comparison_gets_one_system_note_and_is_then_satisfied(self):
        provider = ScriptedProvider([
            {'text': '{"mode": "retrieve", "actions": ["query", "compare"]}'},
            {'tool_calls': [{'id': '1', 'name': 'query_dataset', 'arguments': {}}]},
            {'tool_calls': [{'id': '2', 'name': 'query_dataset',
                             'arguments': {'compare': 'previous_period'}}]},
            {'text': 'Attendance is down 30.4 points from last month.'},
        ], model='qwen2.5:14b')

        with mock.patch('agent.tools.registry._REGISTRY', {'query_dataset': self._dataset_tool()}):
            text, _events, result = await self.run_turn(
                provider, history=[Message(role='user', content='attendance vs last month')],
            )

        self.assertIn('30.4', text)
        self.assertEqual(result.ledger.completion, {'missing': [], 'partial': False})

        # Added once -- present from the round after the uncompared call
        # onward (it is never removed), but never appended a second time
        # even though it stays in scope for the rest of the turn.
        final_snapshot = provider.calls[-1]['messages']
        note_occurrences = [
            m for m in final_snapshot
            if getattr(m, 'role', None) == 'system'
            and 'Still missing' in (getattr(m, 'content', '') or '')
        ]
        self.assertEqual(len(note_occurrences), 1)

        first_round_snapshot = provider.calls[1]['messages']
        self.assertFalse(any(
            'Still missing' in (getattr(m, 'content', '') or '')
            for m in first_round_snapshot
        ), "the note must not exist before the first (uncompared) call even ran")

    @override_settings(NEXORA_AI_INTERPRETER='on')
    async def test_a_comparison_never_asked_for_is_certified_partial(self):
        """The model calls the tool but never asks for the comparison this
        turn's own actions named -- steps run out, and the check says so."""
        provider = ScriptedProvider([
            {'text': '{"mode": "retrieve", "actions": ["query", "compare"]}'},
            {'tool_calls': [{'id': '1', 'name': 'query_dataset', 'arguments': {}}]},
            {'tool_calls': [{'id': '2', 'name': 'query_dataset', 'arguments': {}}]},
            {'tool_calls': [{'id': '3', 'name': 'query_dataset', 'arguments': {}}]},
            {'text': "Attendance is 61.5% this month."},
        ], model='qwen2.5:14b')

        with mock.patch('agent.tools.registry._REGISTRY', {'query_dataset': self._dataset_tool()}):
            _text, _events, result = await self.run_turn(
                provider, history=[Message(role='user', content='attendance vs last month')],
            )

        self.assertEqual(result.ledger.completion, {'missing': ['compare'], 'partial': True})

    @override_settings(NEXORA_AI_INTERPRETER='on')
    async def test_no_actions_at_all_means_nothing_to_certify(self):
        provider = ScriptedProvider([
            {'text': '{"mode": "converse"}'},
            {'text': 'Hello!'},
        ], model='qwen2.5:14b')

        _text, _events, result = await self.run_turn(
            provider, history=[Message(role='user', content='hi')],
        )

        self.assertIsNone(result.ledger.completion)

    async def test_interpreter_off_never_certifies_anything(self):
        """The default. No spec is ever computed, so there is nothing for
        this check to compare against -- and it must not pretend otherwise."""
        provider = ScriptedProvider([{'text': 'Hello!'}], model='qwen2.5:14b')

        _text, _events, result = await self.run_turn(provider)

        self.assertIsNone(result.ledger.completion)


class FigureCheckShadowModeTests(LoopTestCase):
    """NEXORA_AI_FIGURE_GATE: off logs nothing; shadow logs, never blocks."""

    def _attendance_tool(self):
        return ToolSpec(
            name='attendance_summary', description='Attendance summary',
            summary='Attendance summary',
            parameters={'type': 'object', 'properties': {}, 'required': []},
            handler=lambda a, c: ok('Attendance is 61.5% this month.'),
            requires=(('my-leave-requests', 'view'),),
            triggers=('attendance',),
        )

    async def test_off_by_default_never_touches_the_ledger(self):
        provider = ScriptedProvider([
            {'tool_calls': [{'id': '1', 'name': 'attendance_summary', 'arguments': {}}]},
            {'text': 'Attendance is 88.2% this month.'},  # a real, uncaught wrong figure
        ], model='qwen2.5:14b')

        with mock.patch('agent.tools.registry._REGISTRY', {'attendance_summary': self._attendance_tool()}):
            text, _events, result = await self.run_turn(provider)

        self.assertIn('88.2%', text)  # never blocked -- the flag is off
        self.assertIsNone(result.ledger.figures)

    @override_settings(NEXORA_AI_FIGURE_GATE='shadow')
    async def test_shadow_logs_an_unsupported_figure_without_changing_the_reply(self):
        provider = ScriptedProvider([
            {'tool_calls': [{'id': '1', 'name': 'attendance_summary', 'arguments': {}}]},
            {'text': 'Attendance is 88.2% this month.'},
        ], model='qwen2.5:14b')

        with mock.patch('agent.tools.registry._REGISTRY', {'attendance_summary': self._attendance_tool()}):
            text, _events, result = await self.run_turn(provider)

        self.assertIn('88.2%', text)  # shadow never rewrites what was said
        self.assertEqual(result.ledger.figures, {'unsupported': [88.2]})

    @override_settings(NEXORA_AI_FIGURE_GATE='shadow')
    async def test_shadow_logs_nothing_unsupported_for_a_correct_reply(self):
        provider = ScriptedProvider([
            {'tool_calls': [{'id': '1', 'name': 'attendance_summary', 'arguments': {}}]},
            {'text': 'Attendance is 61.5% this month.'},
        ], model='qwen2.5:14b')

        with mock.patch('agent.tools.registry._REGISTRY', {'attendance_summary': self._attendance_tool()}):
            _text, _events, result = await self.run_turn(provider)

        self.assertEqual(result.ledger.figures, {'unsupported': []})

    @override_settings(NEXORA_AI_FIGURE_GATE='shadow')
    async def test_a_figure_the_user_themselves_stated_is_never_flagged(self):
        provider = ScriptedProvider([{'text': 'Yes, 25 days is correct.'}], model='qwen2.5:14b')

        _text, _events, result = await self.run_turn(
            provider, history=[Message(role='user', content='is my balance 25 days?')],
        )

        self.assertEqual(result.ledger.figures, {'unsupported': []})

    @override_settings(NEXORA_AI_FIGURE_GATE='shadow')
    async def test_a_turn_with_no_tool_call_and_no_figures_logs_an_empty_result(self):
        provider = ScriptedProvider([{'text': 'Hello, how can I help?'}], model='qwen2.5:14b')

        _text, _events, result = await self.run_turn(provider)

        self.assertEqual(result.ledger.figures, {'unsupported': []})

    @override_settings(NEXORA_AI_FIGURE_GATE='shadow')
    async def test_a_location_count_from_scope_note_is_never_flagged(self):
        """The first real live check this shipped against caught exactly
        this: 'across your 19 permitted locations' is a real, correct number
        from the executor's own scoping (agent.tools.executor._apply_scope),
        reaching the model only through ToolResult.scope_note -- not
        `for_user`, which collect_known_values originally read alone."""
        tool = ToolSpec(
            name='attendance_summary', description='Attendance summary',
            summary='Attendance summary',
            parameters={'type': 'object', 'properties': {}, 'required': []},
            handler=lambda a, c: ok('Attendance is 61.5% this month.'),
            requires=(('my-leave-requests', 'view'),), scope=Scope.LOCATION,
            triggers=('attendance',),
        )
        locations = tuple({'id': i, 'name': f'Site {i}', 'company_id': 4} for i in range(19))
        provider = ScriptedProvider([
            {'tool_calls': [{'id': '1', 'name': 'attendance_summary', 'arguments': {}}]},
            {'text': 'Attendance is 61.5% this month, across your 19 permitted locations.'},
        ], model='qwen2.5:14b')

        with mock.patch('agent.tools.registry._REGISTRY', {'attendance_summary': tool}):
            _text, _events, result = await self.run_turn(
                provider, snapshot=a_snapshot(locations=locations),
                history=[Message(role='user', content='what is my attendance rate')],
            )

        self.assertEqual(result.ledger.figures, {'unsupported': []})


class FactsBlockTests(LoopTestCase):
    """NEXORA_AI_FACTS_BLOCK: off sends nothing; on streams 'facts'/'assumed'
    events and persists them to Message.blocks, built from this turn's real
    evidence and decision.assumed -- never from the model's own text."""

    def _attendance_tool(self, evidence=()):
        return ToolSpec(
            name='attendance_summary', description='Attendance summary',
            summary='Attendance summary',
            parameters={'type': 'object', 'properties': {}, 'required': []},
            handler=lambda a, c: ok('Attendance is 63.8% this month.', evidence=evidence),
            requires=(('my-leave-requests', 'view'),),
            triggers=('attendance',),
        )

    def _evidence(self):
        return (EvidenceRecord(provider='attendance.summary', values={'rate': 63.8}),)

    async def test_off_by_default_sends_no_facts_event_or_block(self):
        provider = ScriptedProvider([
            {'tool_calls': [{'id': '1', 'name': 'attendance_summary', 'arguments': {}}]},
            {'text': 'Attendance is 63.8% this month.'},
        ], model='qwen2.5:14b')

        with mock.patch('agent.tools.registry._REGISTRY',
                         {'attendance_summary': self._attendance_tool(self._evidence())}):
            _text, events, result = await self.run_turn(provider)

        self.assertFalse(any(e['event'] == 'facts' for e in events))
        self.assertNotIn('facts', result.blocks)

    @override_settings(NEXORA_AI_FACTS_BLOCK='on')
    async def test_on_streams_a_fact_from_real_evidence_and_persists_it(self):
        provider = ScriptedProvider([
            {'tool_calls': [{'id': '1', 'name': 'attendance_summary', 'arguments': {}}]},
            {'text': 'Attendance is 63.8% this month.'},
        ], model='qwen2.5:14b')

        with mock.patch('agent.tools.registry._REGISTRY',
                         {'attendance_summary': self._attendance_tool(self._evidence())}):
            _text, events, result = await self.run_turn(provider)

        fact_events = [e for e in events if e['event'] == 'facts']
        self.assertEqual(fact_events[0]['data']['items'], [{'label': 'Rate', 'value': '63.8'}])
        self.assertEqual(result.blocks['facts'], [{'label': 'Rate', 'value': '63.8'}])

    @override_settings(NEXORA_AI_FACTS_BLOCK='on')
    async def test_on_with_no_evidence_sends_no_facts_event_or_block(self):
        provider = ScriptedProvider([
            {'tool_calls': [{'id': '1', 'name': 'attendance_summary', 'arguments': {}}]},
            {'text': 'Attendance is 63.8% this month.'},
        ], model='qwen2.5:14b')

        with mock.patch('agent.tools.registry._REGISTRY',
                         {'attendance_summary': self._attendance_tool()}):
            _text, events, result = await self.run_turn(provider)

        self.assertFalse(any(e['event'] == 'facts' for e in events))
        self.assertNotIn('facts', result.blocks)

    @override_settings(NEXORA_AI_FACTS_BLOCK='on', NEXORA_AI_INTERPRETER='on')
    async def test_on_streams_assumed_field_names_from_the_decision(self):
        provider = ScriptedProvider([
            {'text': '{"mode": "converse", '
                     '"unresolved": [{"field": "period", "consequence": "assume"}]}'},
            {'text': 'Assumed: period = this year. Hi!'},
        ], model='qwen2.5:14b')

        _text, events, result = await self.run_turn(
            provider, history=[Message(role='user', content='hows my leave looking')],
        )

        assumed_events = [e for e in events if e['event'] == 'assumed']
        self.assertEqual(assumed_events[0]['data']['fields'], ['period'])
        self.assertEqual(result.blocks['assumed'], ['period'])

    @override_settings(NEXORA_AI_FACTS_BLOCK='off', NEXORA_AI_INTERPRETER='on')
    async def test_facts_block_off_suppresses_assumed_even_when_interpreter_is_on(self):
        """The two flags are independent: turning the interpreter's own
        decisions on must not, by itself, start sending data to the
        frontend -- that is this flag's job alone."""
        provider = ScriptedProvider([
            {'text': '{"mode": "converse", '
                     '"unresolved": [{"field": "period", "consequence": "assume"}]}'},
            {'text': 'Assumed: period = this year. Hi!'},
        ], model='qwen2.5:14b')

        _text, events, result = await self.run_turn(
            provider, history=[Message(role='user', content='hows my leave looking')],
        )

        self.assertFalse(any(e['event'] == 'assumed' for e in events))
        self.assertNotIn('assumed', result.blocks)
