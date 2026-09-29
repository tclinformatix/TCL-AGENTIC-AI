"""The interpreter never raises, and never lets a bad reply through as a spec.

Split the way the module is split: :func:`build_messages` is pure and tested
without a model; :func:`interpret` is tested against stub providers that
stand in for "the model answered", "the model errored", and "the backend
errored", because those are the three shapes a real call can take and the
fallback has to be right for every one of them.
"""
from django.test import SimpleTestCase, TestCase

from agent.budget import BUDGETS, Tier
from agent.intent.interpreter import build_messages, interpret
from agent.providers.base import ProviderError, StreamChunk
from agent.tools.registry import Scope, ToolSpec


def make_spec(name, summary='Does the thing.'):
    return ToolSpec(
        name=name, description=f'{name} description', parameters={'type': 'object', 'properties': {}},
        handler=lambda *a, **k: None, summary=summary, scope=Scope.SELF,
    )


class StubProvider:
    """Answers `.complete()` with whatever this test wants, once."""

    def __init__(self, text=None, exc=None):
        self.text = text
        self.exc = exc
        self.calls = []

    async def complete(self, messages, tools=None, **options):
        self.calls.append(messages)
        if self.exc:
            raise self.exc
        return StreamChunk(type=StreamChunk.DONE, text=self.text)


class BuildMessagesTests(SimpleTestCase):
    def test_lists_only_the_specs_the_caller_may_use(self):
        messages = build_messages('hi', [make_spec('leave_balance', 'Your leave balance.')])
        user = messages[1].content
        self.assertIn('leave_balance', user)
        self.assertIn('Your leave balance.', user)

    def test_an_empty_capability_list_says_so_rather_than_nothing(self):
        messages = build_messages('hi', [])
        self.assertIn('no tools available', messages[1].content)

    def test_the_schema_never_tells_the_model_to_write_the_word_none(self):
        # Regression: the prompt used to say "...or none" for capability_hints,
        # and a real run against gpt-5.6-luna took that literally -- it wrote
        # the string "none" as a hint instead of an empty list. Caught by
        # reading shadow-mode data, not by a spec (RequestSpec._clean_strings
        # cannot tell "none" from a real tool name -- see its own docstring).
        messages = build_messages('hi', [])
        system = messages[0].content
        self.assertNotIn('or none"', system)

    def test_recent_turns_are_included_in_order(self):
        messages = build_messages('and tomorrow?', [], recent_turns=[
            ('user', 'who is on leave today'),
            ('assistant', 'Nobody is on leave today.'),
        ])
        user = messages[1].content
        self.assertLess(user.index('who is on leave today'), user.index('Nobody is on leave'))

    def test_the_message_itself_is_always_present(self):
        messages = build_messages('why did overtime increase', [])
        self.assertIn('why did overtime increase', messages[1].content)


class InterpretTests(TestCase):
    async def test_minimal_tier_never_calls_the_provider(self):
        provider = StubProvider(text='{"mode": "retrieve"}')
        spec = await interpret(provider, BUDGETS[Tier.MINIMAL], 'hi', [])
        self.assertEqual(spec.mode, 'converse')
        self.assertEqual(provider.calls, [])

    async def test_a_clean_json_reply_becomes_a_spec(self):
        provider = StubProvider(text='{"mode": "retrieve", "actions": ["query"]}')
        spec = await interpret(provider, BUDGETS[Tier.STANDARD], 'what is my leave balance', [])
        self.assertEqual(spec.mode, 'retrieve')
        self.assertEqual(spec.actions, ('query',))

    async def test_a_reply_wrapped_in_a_markdown_fence_still_parses(self):
        provider = StubProvider(text='Sure!\n```json\n{"mode": "explain"}\n```')
        spec = await interpret(provider, BUDGETS[Tier.STANDARD], 'why', [])
        self.assertEqual(spec.mode, 'explain')

    async def test_unreadable_text_falls_back_to_the_safe_default(self):
        provider = StubProvider(text='I am not going to give you JSON today.')
        spec = await interpret(provider, BUDGETS[Tier.STANDARD], 'hi', [])
        self.assertEqual(spec.mode, 'converse')

    async def test_an_empty_reply_falls_back_to_the_safe_default(self):
        provider = StubProvider(text='')
        spec = await interpret(provider, BUDGETS[Tier.STANDARD], 'hi', [])
        self.assertEqual(spec.mode, 'converse')

    async def test_a_provider_error_falls_back_to_the_safe_default(self):
        provider = StubProvider(exc=ProviderError('rate limited', retryable=True))
        spec = await interpret(provider, BUDGETS[Tier.STANDARD], 'hi', [])
        self.assertEqual(spec.mode, 'converse')

    async def test_an_unexpected_exception_still_falls_back_rather_than_propagating(self):
        provider = StubProvider(exc=RuntimeError('boom'))
        spec = await interpret(provider, BUDGETS[Tier.STANDARD], 'hi', [])
        self.assertEqual(spec.mode, 'converse')

    async def test_advanced_tier_also_calls_the_provider(self):
        provider = StubProvider(text='{"mode": "produce"}')
        spec = await interpret(provider, BUDGETS[Tier.ADVANCED], 'make a report', [])
        self.assertEqual(spec.mode, 'produce')
        self.assertEqual(len(provider.calls), 1)
