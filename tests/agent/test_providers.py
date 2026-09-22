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


class OpenAIDialectTests(SimpleTestCase):
    """Learning what a particular backend will not accept.

    "OpenAI-compatible" is a family, not a specification. OpenAI's own newer
    models reject ``max_tokens`` in favour of ``max_completion_tokens``, accept
    only the default ``temperature``, and refuse function tools on
    ``/v1/chat/completions`` unless reasoning is explicitly off. vLLM, Groq,
    Together and Ollama's ``/v1`` shim want the older spelling and would break
    if the provider simply switched to the new one.

    A table of which model wants which would be wrong the week after it was
    written. The server already says exactly what it objected to, by parameter
    name, in the 400 -- so the provider reads the refusal, adapts, and re-sends.

    What makes this worth pinning is that the failure it replaces was silent in
    the only way that matters: the body naming the offending parameter was read
    and thrown away, so a one-word rename surfaced as "the model server
    returned 400" and nothing else, on every single turn.
    """

    def setUp(self):
        from agent.providers import openai_compatible

        openai_compatible._DIALECT.clear()
        self.addCleanup(openai_compatible._DIALECT.clear)

    def _run(self, refusals, tools=None):
        """Send one call against a server that refuses until it does not.

        ``refusals`` is a list of error bodies to answer with, in order. Returns
        every payload the provider sent, so a test can assert both what it
        learned and that it stopped asking.
        """
        sent = []
        queue = list(refusals)

        class FakeResponse:
            def __init__(self, body):
                self.body = body
                self.status_code = 400 if body else 200

            async def aiter_lines(self):
                yield 'data: [DONE]'

            async def aread(self):
                return (self.body or '').encode()

        class FakeStream:
            def __init__(self, body):
                self.body = body

            async def __aenter__(self):
                return FakeResponse(self.body)

            async def __aexit__(self, *exc):
                return False

        class FakeClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            def stream(self, method, url, json=None, **kwargs):
                sent.append(json or {})
                return FakeStream(queue.pop(0) if queue else None)

        provider = OpenAICompatibleProvider(
            model='gpt-5.6-luna', base_url='https://api.openai.com/v1',
            temperature=0.2, max_tokens=1024,
        )

        async def run():
            async for _ in provider.stream_chat(
                [ChatMessage(role='user', content='hi')], tools=tools,
            ):
                pass

        with mock.patch(
            'agent.providers.openai_compatible.httpx.AsyncClient',
            return_value=FakeClient(),
        ):
            asyncio.run(run())
        return sent

    @staticmethod
    def _refusal(param, code=None, message='no'):
        import json as _json

        return _json.dumps(
            {'error': {'message': message, 'param': param, 'code': code}}
        )

    def test_max_tokens_is_renamed_after_the_server_says_so(self):
        sent = self._run([
            self._refusal('max_tokens', 'unsupported_parameter'),
        ])
        self.assertEqual(len(sent), 2)
        self.assertIn('max_tokens', sent[0])
        self.assertNotIn('max_tokens', sent[1])
        self.assertEqual(sent[1]['max_completion_tokens'], 1024)

    def test_temperature_is_dropped_rather_than_sent_as_the_default(self):
        """A model that accepts only its own default is one whose default this
        service should not be restating."""
        sent = self._run([
            self._refusal('temperature', 'unsupported_value'),
        ])
        self.assertEqual(sent[0]['temperature'], 0.2)
        self.assertNotIn('temperature', sent[1])

    def test_reasoning_is_turned_off_only_for_a_call_that_carries_tools(self):
        """The refusal names no `code`, so the parameter name is all there is
        to match on -- and turning reasoning off is a real cost, so it is not
        paid on turns with no tool to call."""
        sent = self._run([self._refusal('reasoning_effort')], tools=[{
            'name': 'leave_balance', 'description': 'd',
            'parameters': {'type': 'object', 'properties': {}},
        }])
        self.assertNotIn('reasoning_effort', sent[0])
        self.assertEqual(sent[1]['reasoning_effort'], 'none')

        # Learned, but a toolless call is not refused and does not pay for it.
        toolless = self._run([])
        self.assertNotIn('reasoning_effort', toolless[0])

    def test_all_three_are_learned_in_one_call(self):
        """They arrive one at a time -- a server reports the first thing it
        objects to -- and `gpt-5.6-luna` objects to all three."""
        sent = self._run(
            [
                self._refusal('max_tokens', 'unsupported_parameter'),
                self._refusal('temperature', 'unsupported_value'),
                self._refusal('reasoning_effort'),
            ],
            tools=[{'name': 'leave_balance', 'description': 'd',
                    'parameters': {'type': 'object', 'properties': {}}}],
        )
        self.assertEqual(len(sent), 4)
        final = sent[-1]
        self.assertEqual(final['max_completion_tokens'], 1024)
        self.assertNotIn('temperature', final)
        self.assertEqual(final['reasoning_effort'], 'none')

    def test_what_it_learned_is_used_on_the_next_call_without_asking_again(self):
        """Discovery costs one request per quirk per process, not per turn."""
        self._run([self._refusal('max_tokens', 'unsupported_parameter')])
        second = self._run([])
        self.assertEqual(len(second), 1)
        self.assertEqual(second[0]['max_completion_tokens'], 1024)

    def test_a_refusal_it_cannot_act_on_is_raised_rather_than_retried(self):
        from agent.providers.base import ProviderError

        with self.assertRaises(ProviderError):
            self._run([self._refusal('messages', 'invalid_request_error')] * 6)

    def test_the_same_complaint_twice_stops_rather_than_looping(self):
        """A quirk already applied and refused again means something else is
        wrong. Re-sending the identical request would not terminate."""
        from agent.providers.base import ProviderError

        with self.assertRaises(ProviderError):
            self._run([self._refusal('max_tokens', 'unsupported_parameter')] * 6)


class ReplayedToolCallShapeTests(SimpleTestCase):
    """The second round of a turn that used a tool.

    Round one sends the question and gets back a tool call. Round two has to
    send that call *back*, followed by its result, so the model can answer from
    it. Every useful turn the assistant has goes through this, and the two
    backends disagree about it twice:

    * OpenAI wants ``function.arguments`` as a JSON **string** and rejects the
      request with ``expected a string, but got an object`` otherwise. Ollama's
      native ``/api/chat`` wants the object.
    * OpenAI pairs a result with its call by ``tool_call_id`` and refuses a
      ``role: tool`` turn without one. Ollama pairs by name and ignores it.

    Neither shows up until a tool has actually been called, so both survived
    the switch to a hosted model and turned every lookup into a 400 on the
    round after the lookup succeeded.
    """

    def test_ollama_gets_arguments_as_an_object(self):
        from agent.providers.base import normalise_tool_calls

        calls = normalise_tool_calls(
            [{'id': 'c1', 'name': 'leave_balance', 'arguments': {'year': 2026}}],
        )
        self.assertEqual(calls[0]['function']['arguments'], {'year': 2026})

    def test_openai_gets_arguments_as_a_json_string(self):
        from agent.providers.base import normalise_tool_calls

        calls = normalise_tool_calls(
            [{'id': 'c1', 'name': 'leave_balance', 'arguments': {'year': 2026}}],
            json_arguments=True,
        )
        self.assertEqual(calls[0]['function']['arguments'], '{"year": 2026}')

    def test_both_shapes_the_codebase_builds_are_accepted(self):
        """`agent.loop` nests the call and `agent.runtime` leaves it flat. A
        normaliser that handled only one would break whichever path it missed,
        and the runtime's path is the one that narrates a completed write."""
        from agent.providers.base import normalise_tool_calls

        flat = {'id': 'outcome', 'name': 'apply_for_leave', 'arguments': {}}
        nested = {'id': 'c1', 'type': 'function',
                  'function': {'name': 'apply_for_leave', 'arguments': {}}}
        for call in (flat, nested):
            with self.subTest(shape=call.get('function') and 'nested' or 'flat'):
                out = normalise_tool_calls([call])[0]
                self.assertEqual(out['type'], 'function')
                self.assertEqual(out['function']['name'], 'apply_for_leave')
                self.assertTrue(out['id'])

    def test_a_tool_result_carries_the_id_of_the_call_it_answers(self):
        from agent.budget import BUDGETS, Tier
        from agent.prompts import tool_result_message
        from agent.tools.results import ok

        message = tool_result_message(
            'leave_balance', ok('5 days'), BUDGETS[Tier.ADVANCED],
            call_id='call_abc',
        )
        self.assertEqual(message.role, 'tool')
        self.assertEqual(message.tool_call_id, 'call_abc')

    def test_a_tool_result_falls_back_to_the_name_when_there_is_no_id(self):
        """The same fallback the assistant turn uses, so the pair still agree.
        A backend that reports no id must still be answerable."""
        from agent.budget import BUDGETS, Tier
        from agent.prompts import tool_result_message
        from agent.tools.results import ok

        message = tool_result_message(
            'leave_balance', ok('5 days'), BUDGETS[Tier.ADVANCED],
        )
        self.assertEqual(message.tool_call_id, 'leave_balance')

    def test_the_openai_payload_is_valid_for_a_second_round(self):
        """End to end on the wire shape: the exact message list the loop builds
        after a tool has returned, as the provider would send it."""
        from agent.providers.base import ChatMessage, normalise_messages

        wire = normalise_messages([
            ChatMessage(role='user', content='balance?'),
            ChatMessage(role='assistant', content='', tool_calls=[{
                'id': 'call_1', 'type': 'function',
                'function': {'name': 'leave_balance', 'arguments': {'year': 2026}},
            }]),
            ChatMessage(role='tool', name='leave_balance', content='5 days',
                        tool_call_id='call_1'),
        ], json_arguments=True)

        self.assertIsInstance(wire[1]['tool_calls'][0]['function']['arguments'], str)
        self.assertEqual(wire[2]['tool_call_id'], wire[1]['tool_calls'][0]['id'])


class NamelessToolCallTests(SimpleTestCase):
    """A tool call with no name is not a tool call.

    The backends split on what they do with one, and both outcomes are bad.
    OpenAI refuses the entire request -- `Invalid
    'messages[9].tool_calls[0].function.name': empty string` -- so the turn
    dies. Ollama accepts it and registers a function called `''`, which the
    model then calls, and the turn quietly loses the ability to do anything.

    Dropping it here means neither happens whatever built it.
    """

    def test_a_call_with_no_name_is_dropped(self):
        from agent.providers.base import normalise_tool_calls

        calls = normalise_tool_calls([
            {'tool': 'leave_balance', 'status': 'ok'},   # an audit-log entry
            {'id': 'c1', 'name': 'leave_balance', 'arguments': {}},
        ])
        self.assertEqual([c['function']['name'] for c in calls], ['leave_balance'])

    def test_a_blank_name_counts_as_no_name(self):
        from agent.providers.base import normalise_tool_calls

        self.assertEqual(normalise_tool_calls([{'name': '   ', 'arguments': {}}]), [])

    def test_a_message_carrying_only_nameless_calls_sends_an_empty_list(self):
        """Not a list with a broken entry in it."""
        from agent.providers.base import ChatMessage, normalise_messages

        wire = normalise_messages([
            ChatMessage(role='assistant', content='hi',
                        tool_calls=[{'tool': 'leave_balance', 'status': 'ok'}]),
        ])
        self.assertEqual(wire[0]['tool_calls'], [])

    def test_rubbish_in_the_list_does_not_raise(self):
        from agent.providers.base import normalise_tool_calls

        self.assertEqual(normalise_tool_calls([None, 'nonsense', 42]), [])


class UnusableResponseTests(SimpleTestCase):
    """What a 4xx that is not a rate limit says to the person reading it.

    "The model server returned 400" is written for whoever reads the logs, and
    it was being shown to somebody who had just asked to apply for leave. It
    names no cause they can address and no next step, and a 4xx here means
    *this service* built a malformed request -- true, but not theirs to fix.
    """

    def test_a_4xx_reads_as_something_a_person_can_act_on(self):
        from agent.providers.openai_compatible import _unusable

        message = _unusable(400)
        self.assertNotIn('400', message)
        self.assertIn('Nothing was changed', message)

    def test_a_5xx_says_it_is_the_far_side_and_worth_retrying(self):
        from agent.providers.openai_compatible import _unusable

        self.assertIn('try again', _unusable(503).lower())
