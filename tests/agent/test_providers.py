"""The provider layer and the compaction that keeps prompts bounded."""
import asyncio
from unittest import mock

from django.test import SimpleTestCase, TestCase, override_settings

from agent.providers import ChatMessage, StreamChunk, available_providers, get_provider
from agent.providers.ollama import OllamaProvider
from agent.providers.openai_compatible import OpenAICompatibleProvider
from agent.providers.registry import reset_instances


class RegistryTests(SimpleTestCase):

    def setUp(self):
        reset_instances()
        self.addCleanup(reset_instances)

    def test_the_shipped_providers_are_registered(self):
        self.assertIn('ollama', available_providers())
        self.assertIn('openai_compatible', available_providers())
        self.assertIn('echo', available_providers())

    @override_settings(LLM_PROVIDER='ollama', LLM_MODEL='llama3.2:3b')
    def test_the_configured_provider_is_returned(self):
        provider = get_provider()
        self.assertIsInstance(provider, OllamaProvider)
        self.assertEqual(provider.model, 'llama3.2:3b')

    @override_settings(LLM_PROVIDER='openai_compatible')
    def test_switching_backend_is_a_settings_change_only(self):
        # The whole point of the layer: no caller changes.
        self.assertIsInstance(get_provider(), OpenAICompatibleProvider)

    def test_an_unknown_provider_is_a_clear_error(self):
        with self.assertRaises(LookupError) as caught:
            get_provider('does-not-exist')
        self.assertIn('Available:', str(caught.exception))

    @override_settings(LLM_PROVIDER='echo', LLM_MODEL='a')
    def test_instances_are_reused_for_the_same_configuration(self):
        self.assertIs(get_provider(), get_provider())

    @override_settings(LLM_PROVIDER='echo')
    def test_overrides_bypass_the_cache(self):
        # So a cheaper model for titling does not replace the configured one
        # for everybody.
        self.assertIsNot(get_provider(), get_provider(model='something-else'))
        self.assertEqual(get_provider(model='tiny').model, 'tiny')


class EchoProviderTests(SimpleTestCase):

    def collect(self, messages):
        # asyncio.run is safe here: the echo provider touches no database.
        async def run():
            provider = get_provider('echo', model='test')
            return [chunk async for chunk in provider.stream_chat(messages)]
        return asyncio.run(run())

    def test_streams_text_then_done(self):
        chunks = self.collect([ChatMessage(role='user', content='hello there')])
        self.assertEqual(chunks[-1].type, StreamChunk.DONE)
        self.assertTrue(any(c.type == StreamChunk.TEXT for c in chunks))

    def test_complete_assembles_the_stream(self):
        async def run():
            provider = get_provider('echo', model='test')
            return await provider.complete([ChatMessage(role='user', content='hi')])
        result = asyncio.run(run())
        self.assertIn('hi', result.text)


class OllamaParsingTests(SimpleTestCase):
    """The parts that do not need a model server: parsing what one sends back."""

    def test_tool_calls_are_flattened_and_given_ids(self):
        # Ollama nests under `function` and supplies no id; the runtime needs
        # one to match a result back to its call.
        calls = OllamaProvider._normalise_tool_calls([
            {'function': {'name': 'get_leave', 'arguments': {'year': 2026}}},
        ])
        self.assertEqual(calls[0]['name'], 'get_leave')
        self.assertEqual(calls[0]['arguments'], {'year': 2026})
        self.assertTrue(calls[0]['id'])

    def test_string_arguments_are_parsed(self):
        calls = OllamaProvider._normalise_tool_calls([
            {'function': {'name': 'x', 'arguments': '{"a": 1}'}},
        ])
        self.assertEqual(calls[0]['arguments'], {'a': 1})

    def test_unparseable_arguments_are_kept_rather_than_dropped(self):
        # A refusable call the model can be told about beats one that silently
        # vanished.
        calls = OllamaProvider._normalise_tool_calls([
            {'function': {'name': 'x', 'arguments': '{not json'}},
        ])
        self.assertIn('_raw', calls[0]['arguments'])

    def test_a_missing_model_gets_a_message_that_names_the_cause(self):
        message = OllamaProvider._error_message(404, '{"error":"model not found"}')
        self.assertIn('not installed', message)


class OpenAICompatibleParsingTests(SimpleTestCase):

    def test_fragmented_tool_calls_are_reassembled(self):
        # Arguments arrive a few characters at a time across many frames.
        pending = {}
        OpenAICompatibleProvider._accumulate_tool_call(
            pending, {'index': 0, 'id': 'call_1', 'function': {'name': 'lookup'}},
        )
        OpenAICompatibleProvider._accumulate_tool_call(
            pending, {'index': 0, 'function': {'arguments': '{"id"'}},
        )
        OpenAICompatibleProvider._accumulate_tool_call(
            pending, {'index': 0, 'function': {'arguments': ': 5}'}},
        )
        calls = OpenAICompatibleProvider._finish_tool_calls(pending)
        self.assertEqual(calls, [{'id': 'call_1', 'name': 'lookup', 'arguments': {'id': 5}}])

    def test_parallel_tool_calls_stay_separate(self):
        pending = {}
        for index, name in enumerate(['a', 'b']):
            OpenAICompatibleProvider._accumulate_tool_call(
                pending,
                {'index': index, 'id': f'c{index}',
                 'function': {'name': name, 'arguments': '{}'}},
            )
        calls = OpenAICompatibleProvider._finish_tool_calls(pending)
        self.assertEqual([c['name'] for c in calls], ['a', 'b'])


class ToolWireShapeTests(SimpleTestCase):
    """What the tool definitions look like when they leave the process.

    The rest of this file tests what providers do with what comes *back*. This
    class tests what goes *out*, because that is where the gap was: the
    registry emits the inner ``{name, description, parameters}`` object and
    every backend in use wants it nested under an OpenAI-style envelope, so
    each provider wrapped its own -- until one of them did not.

    What makes that worth a test rather than a careful reading is the failure
    mode. Ollama does not reject a tool it cannot parse. It accepts it,
    registers a function whose name is the empty string, and the model calls
    *that*. No exception, no 4xx, nothing in any log but a turn that used a
    tool called ``?``. Downstream everything then behaves impeccably -- the
    executor refuses the unknown tool, the honesty gate stops the model
    inventing the balance it failed to fetch -- so the user gets a fluent,
    polite reply suggesting they go and look it up themselves. An assistant
    that has silently lost every one of its abilities is indistinguishable,
    from the outside, from one that never had any.

    So this asserts the envelope on the payload each provider actually builds,
    for every provider that speaks a tool protocol.
    """

    TOOL = {
        'name': 'leave_balance',
        'description': 'How many days of leave you have left.',
        'parameters': {'type': 'object', 'properties': {}},
    }

    PROVIDERS = (
        (OllamaProvider, 'ollama'),
        (OpenAICompatibleProvider, 'openai_compatible'),
    )

    def _payload_for(self, provider, tools=None):
        """The JSON body ``provider`` would send, with the network stubbed.

        Both providers reach the wire through ``client.stream(..., json=...)``,
        so one harness covers both -- and will cover the next one too, which is
        the point: a provider that forgets the envelope fails here rather than
        in production six weeks later.
        """
        sent = {}

        class FakeResponse:
            status_code = 200

            async def aiter_lines(self):
                # A single ``done`` line, which terminates the read loop
                # cleanly in both wire formats.
                yield '{"done": true}'

            async def aread(self):
                return b''

        class FakeStream:
            async def __aenter__(self):
                return FakeResponse()

            async def __aexit__(self, *exc):
                return False

        class FakeClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            def stream(self, method, url, json=None, **kwargs):
                sent.update(json or {})
                return FakeStream()

        async def run():
            async for _ in provider.stream_chat(
                [ChatMessage(role='user', content='hi')], tools=tools,
            ):
                pass

        module = type(provider).__module__
        with mock.patch(f'{module}.httpx.AsyncClient', return_value=FakeClient()):
            asyncio.run(run())
        return sent

    def test_every_provider_nests_tools_under_a_function_envelope(self):
        """The bug, pinned. A flat definition reaches Ollama as a nameless
        function and silently disables tool use for the whole turn."""
        for factory, name in self.PROVIDERS:
            with self.subTest(provider=name):
                payload = self._payload_for(
                    factory(model='m', base_url='http://x'), tools=[self.TOOL],
                )
                self.assertEqual(payload['tools'], [
                    {'type': 'function', 'function': self.TOOL},
                ])

    def test_every_tool_sent_carries_a_name(self):
        """The property the envelope exists to preserve.

        Asserted apart from the shape because this is the half the user meets
        when it breaks: a tool whose name does not survive the trip is a tool
        the model calls as ``''``.
        """
        for factory, name in self.PROVIDERS:
            with self.subTest(provider=name):
                payload = self._payload_for(
                    factory(model='m', base_url='http://x'), tools=[self.TOOL],
                )
                for tool in payload['tools']:
                    self.assertTrue(tool.get('function', {}).get('name'))

    def test_a_toolless_pass_sends_no_tools_key_at_all(self):
        """Not an empty list. ``tool_definitions`` returns ``None`` rather than
        ``[]`` for the same reason: an empty array makes some backends behave
        as though tool use were enabled but impossible. The loop's final pass
        relies on this to force an answer."""
        for factory, name in self.PROVIDERS:
            with self.subTest(provider=name):
                payload = self._payload_for(factory(model='m', base_url='http://x'))
                self.assertNotIn('tools', payload)
