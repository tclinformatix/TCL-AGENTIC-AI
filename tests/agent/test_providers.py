"""The provider layer and the compaction that keeps prompts bounded."""
import asyncio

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
