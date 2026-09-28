"""Ollama, talking its native ``/api/chat`` protocol.

The native endpoint rather than Ollama's OpenAI-compatible ``/v1`` shim,
because the native one reports ``prompt_eval_count``/``eval_count`` (so token
accounting works) and passes tool calls through as structured JSON rather than
as a string that has to be parsed back.

The wire format is newline-delimited JSON, not SSE: one JSON object per line,
each carrying the next fragment, with a final object carrying ``done: true``
and the counts. That is why this file parses lines and
:mod:`agent.providers.openai_compatible` parses ``data:`` frames.
"""
import json
import logging

import httpx

from .base import (LLMProvider, ProviderError, StreamChunk, Usage,
                   flatten_to_text, normalise_messages, normalise_tools)

logger = logging.getLogger('nexora_ai.agent')


class OllamaProvider(LLMProvider):

    name = 'ollama'

    async def stream_chat(self, messages, tools=None, **options):
        payload = {
            'model': self.model,
            'messages': flatten_to_text(normalise_messages(messages)),
            'stream': True,
            'options': {
                'temperature': options.get('temperature', self.temperature),
                'num_predict': options.get('max_tokens', self.max_tokens),
            },
        }
        if tools:
            payload['tools'] = normalise_tools(tools)

        # Connect quickly but read patiently: a local model's first token can
        # take a long time on a loaded box, while a slow *connect* means the
        # model server is gone and we should say so rather than hang.
        timeout = httpx.Timeout(
            self.request_timeout, connect=self.connect_timeout,
            read=self.request_timeout, write=self.connect_timeout,
        )

        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                async with client.stream(
                    'POST', f'{self.base_url}/api/chat', json=payload
                ) as response:
                    if response.status_code >= 400:
                        body = (await response.aread()).decode('utf-8', 'replace')
                        raise ProviderError(
                            self._error_message(response.status_code, body),
                            # A 5xx from the model server is worth another try;
                            # a 4xx means the request itself was wrong.
                            retryable=response.status_code >= 500,
                            status_code=response.status_code,
                        )

                    async for chunk in self._read(response):
                        yield chunk

        except httpx.TimeoutException:
            raise ProviderError(
                "The assistant took too long to respond.", retryable=True
            )
        except httpx.RequestError as exc:
            logger.warning("Ollama unreachable at %s: %s", self.base_url, exc)
            raise ProviderError(
                "The assistant is not available right now.", retryable=True
            )

    async def _read(self, response):
        async for line in response.aiter_lines():
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                # A malformed line is the model server's problem, not a reason
                # to abandon a reply that is otherwise arriving fine.
                logger.warning("Ollama produced an unparseable line: %.200s", line)
                continue

            message = event.get('message') or {}

            text = message.get('content') or ''
            if text:
                yield StreamChunk(type=StreamChunk.TEXT, text=text)

            tool_calls = message.get('tool_calls')
            if tool_calls:
                yield StreamChunk(
                    type=StreamChunk.TOOL_CALLS,
                    tool_calls=self._normalise_tool_calls(tool_calls),
                )

            if event.get('done'):
                yield StreamChunk(
                    type=StreamChunk.DONE,
                    usage=Usage(
                        prompt_tokens=event.get('prompt_eval_count'),
                        completion_tokens=event.get('eval_count'),
                    ),
                    raw=event,
                )
                return

    @staticmethod
    def _normalise_tool_calls(tool_calls):
        """Flatten Ollama's tool calls into the one shape the runtime handles.

        Ollama nests the call under ``function`` and gives no id. The runtime
        needs an id to match a result back to its call, so one is synthesised
        from the position -- stable within a turn, which is all that is needed.
        """
        normalised = []
        for index, call in enumerate(tool_calls):
            function = call.get('function') or {}
            arguments = function.get('arguments')
            if isinstance(arguments, str):
                try:
                    arguments = json.loads(arguments)
                except json.JSONDecodeError:
                    arguments = {'_raw': arguments}
            normalised.append({
                'id': call.get('id') or f'call_{index}',
                'name': function.get('name', ''),
                'arguments': arguments or {},
            })
        return normalised

    @staticmethod
    def _error_message(status_code, body):
        if status_code == 404:
            # Overwhelmingly the cause: the model was never pulled on this box.
            return "The configured model is not installed on the model server."
        return f"The model server returned {status_code}: {body[:200]}"

    async def health(self):
        try:
            timeout = httpx.Timeout(5.0, connect=self.connect_timeout)
            async with httpx.AsyncClient(timeout=timeout) as client:
                response = await client.get(f'{self.base_url}/api/tags')
                response.raise_for_status()
                installed = [m.get('name') for m in response.json().get('models', [])]
        except Exception as exc:
            return {'ok': False, 'provider': self.name, 'error': str(exc)}

        # Tags come back as "llama3.2:3b"; a configured model without a tag
        # still matches the default-tagged one the user almost certainly means.
        model_present = any(
            name == self.model or name.split(':')[0] == self.model.split(':')[0]
            for name in installed if name
        )
        return {
            'ok': True,
            'provider': self.name,
            'model': self.model,
            'model_installed': model_present,
        }
