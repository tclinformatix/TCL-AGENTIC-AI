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

from django.test import TestCase, override_settings

from agent.loop import AgentLoop
from agent.providers.base import LLMProvider, StreamChunk, Usage
from agent.tools.registry import Scope, ToolSpec
from agent.tools.results import ok
from authentication.access_client import AccessSnapshot, AccessUnavailable
from authentication.models import NexoraUser
from conversations.models import Conversation, Message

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
        permissions=permissions if permissions is not None else {'employee-leave': ['view']},
        locations=locations,
        companies=({'id': 4, 'name': 'Tanvir Constructions Ltd'},),
    )


class LoopTestCase(TestCase):

    def setUp(self):
        self.conversation = Conversation.objects.create(
            user_id=USER_ID, company_reference_id=4,
        )

    async def run_turn(self, provider, snapshot=None, error=None, history=None):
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
            async for event in loop.run(history or [], [], None):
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
        self.assertIn('not able to', text)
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
            handler=handler, requires=(('employee-leave', 'view'),),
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
            handler=handler, requires=(('employee-leave', 'view'),),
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
            handler=lambda a, c: ok('x'), requires=(('employee-leave', 'view'),),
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
