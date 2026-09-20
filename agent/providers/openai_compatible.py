"""Any backend speaking the OpenAI chat-completions protocol.

One adapter, many backends: OpenAI itself, vLLM, LiteLLM, Together, Groq, and
Ollama's own ``/v1`` shim all accept this exact request. That is why this is
the second provider implemented -- it is the cheapest possible way to make
"switch to a hosted model" true, and it needs only ``LLM_BASE_URL``,
``LLM_API_KEY`` and ``LLM_MODEL`` in .env.

The wire format here *is* SSE: ``data: {...}`` frames terminated by
``data: [DONE]``.
"""
import json
import logging

import httpx

from .base import LLMProvider, ProviderError, StreamChunk, Usage, normalise_messages

logger = logging.getLogger('nexora_ai.agent')


class OpenAICompatibleProvider(LLMProvider):

    name = 'openai_compatible'

    def _headers(self):
        headers = {'Content-Type': 'application/json'}
        if self.api_key:
            headers['Authorization'] = f'Bearer {self.api_key}'
        return headers

    async def stream_chat(self, messages, tools=None, **options):
        payload = {
            'model': self.model,
            'messages': normalise_messages(messages),
            'stream': True,
            'temperature': options.get('temperature', self.temperature),
            'max_tokens': options.get('max_tokens', self.max_tokens),
            # Not every backend supports this, but those that do report usage
            # on the final frame instead of leaving token counts unknown.
            'stream_options': {'include_usage': True},
        }
        if tools:
            payload['tools'] = [
                {'type': 'function', 'function': tool} for tool in tools
            ]

        timeout = httpx.Timeout(
            self.request_timeout, connect=self.connect_timeout,
            read=self.request_timeout, write=self.connect_timeout,
        )

        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                async with client.stream(
                    'POST', f'{self.base_url}/chat/completions',
                    json=payload, headers=self._headers(),
                ) as response:
                    if response.status_code >= 400:
                        body = (await response.aread()).decode('utf-8', 'replace')
                        raise ProviderError(
                            f"The model server returned {response.status_code}",
                            # 429 is rate limiting: worth retrying, unlike the
                            # rest of the 4xx range.
                            retryable=response.status_code >= 500 or response.status_code == 429,
                            status_code=response.status_code,
                        )
                    async for chunk in self._read(response):
                        yield chunk

        except httpx.TimeoutException:
            raise ProviderError("The assistant took too long to respond.", retryable=True)
        except httpx.RequestError as exc:
            logger.warning("Model server unreachable at %s: %s", self.base_url, exc)
            raise ProviderError("The assistant is not available right now.", retryable=True)

    async def _read(self, response):
        # Tool calls arrive in fragments across many frames -- the name in one,
        # the arguments a few characters at a time in the next several -- so
        # they are accumulated by index and emitted once, whole.
        pending_tools = {}
        usage = None

        async for line in response.aiter_lines():
            line = line.strip()
            if not line or not line.startswith('data:'):
                continue
            data = line[5:].strip()
            if data == '[DONE]':
                break
            try:
                event = json.loads(data)
            except json.JSONDecodeError:
                logger.warning("Model server produced an unparseable frame: %.200s", data)
                continue

            if event.get('usage'):
                usage = Usage(
                    prompt_tokens=event['usage'].get('prompt_tokens'),
                    completion_tokens=event['usage'].get('completion_tokens'),
                )

            for choice in event.get('choices') or []:
                delta = choice.get('delta') or {}

                text = delta.get('content')
                if text:
                    yield StreamChunk(type=StreamChunk.TEXT, text=text)

                for fragment in delta.get('tool_calls') or []:
                    self._accumulate_tool_call(pending_tools, fragment)

        if pending_tools:
            yield StreamChunk(
                type=StreamChunk.TOOL_CALLS,
                tool_calls=self._finish_tool_calls(pending_tools),
            )

        yield StreamChunk(type=StreamChunk.DONE, usage=usage)

    @staticmethod
    def _accumulate_tool_call(pending, fragment):
        index = fragment.get('index', 0)
        entry = pending.setdefault(index, {'id': '', 'name': '', 'arguments': ''})
        if fragment.get('id'):
            entry['id'] = fragment['id']
        function = fragment.get('function') or {}
        if function.get('name'):
            entry['name'] = function['name']
        if function.get('arguments'):
            entry['arguments'] += function['arguments']

    @staticmethod
    def _finish_tool_calls(pending):
        calls = []
        for index in sorted(pending):
            entry = pending[index]
            try:
                arguments = json.loads(entry['arguments']) if entry['arguments'] else {}
            except json.JSONDecodeError:
                # Keep the raw string rather than dropping the call: the
                # runtime can refuse it with a message the model understands,
                # which is more useful than a call that silently vanished.
                arguments = {'_raw': entry['arguments']}
            calls.append({
                'id': entry['id'] or f'call_{index}',
                'name': entry['name'],
                'arguments': arguments,
            })
        return calls

    async def health(self):
        try:
            timeout = httpx.Timeout(5.0, connect=self.connect_timeout)
            async with httpx.AsyncClient(timeout=timeout) as client:
                response = await client.get(f'{self.base_url}/models', headers=self._headers())
                response.raise_for_status()
        except Exception as exc:
            return {'ok': False, 'provider': self.name, 'error': str(exc)}
        return {'ok': True, 'provider': self.name, 'model': self.model}
