"""Any backend speaking the OpenAI chat-completions protocol.

One adapter, many backends: OpenAI itself, vLLM, LiteLLM, Together, Groq, and
Ollama's own ``/v1`` shim all accept this exact request. That is why this is
the second provider implemented -- it is the cheapest possible way to make
"switch to a hosted model" true, and it needs only ``LLM_BASE_URL``,
``LLM_API_KEY`` and ``LLM_MODEL`` in .env.

The wire format here *is* SSE: ``data: {...}`` frames terminated by
``data: [DONE]``.

**One protocol, several dialects.** "OpenAI-compatible" is a family, not a
specification, and the members disagree about the request even while agreeing
about the response. OpenAI's own newer models reject ``max_tokens`` and want
``max_completion_tokens``; several of them accept only the default
``temperature``. vLLM, Groq, Together and Ollama's ``/v1`` shim want the older
spelling and would break if this simply switched. A hardcoded list of which
model wants which would be wrong the week after it was written -- that is the
same trap the tier table in :mod:`agent.budget` is careful about, and here
there is a better option: the server says exactly what it objected to, by name,
in the 400. So this reads the refusal and adapts, once per model, and the
second attempt is the one that runs. Discovery costs one request per quirk per
process, and only on a backend that has the quirk.
"""
import asyncio
import json
import logging

import httpx

from .base import (LLMProvider, ProviderError, StreamChunk, Usage,
                   humanise_wait, normalise_messages, normalise_tools,
                   retry_after_seconds)

logger = logging.getLogger('nexora_ai.agent')

#: What a backend has told us it will not accept, keyed by ``(base_url,
#: model)``. Class-level rather than per-instance because the registry rebuilds
#: providers on a settings change and a quirk is a property of the far side,
#: not of our object.
_DIALECT = {}

#: How many times one call may be re-sent after a refusal it can act on. Three
#: quirks are known and all three appear together on ``gpt-5.6-luna``, so this
#: is one more than that: enough to learn them all and still make the attempt
#: that works. It exists to make a misread refusal terminate, not to retry a
#: genuine failure.
_MAX_ADAPTATIONS = 5

#: A 429 whose countdown is no longer than this is waited out here rather than
#: handed to the user. Hosted limits are often per-minute, and a cap that
#: refills in two seconds is not something worth telling somebody about --
#: they would spend longer reading the apology than the wait. Anything longer
#: is theirs to know about, because it changes what they do next.
_ABSORB_WAIT = 4.0

#: How many short waits one call may sit through. Bounded because the caller is
#: a person watching a cursor: better a clear "try again shortly" than a reply
#: that silently takes half a minute to start.
_MAX_RATE_LIMIT_WAITS = 2

#: Appended when the backend stops for length (``finish_reason == 'length'``).
CUT_SHORT_NOTE = (
    "\n\nThat is as much as fits in one reply, so this answer is not complete. "
    "Ask me to continue and I will carry on from here."
)


class OpenAICompatibleProvider(LLMProvider):

    name = 'openai_compatible'

    def _headers(self):
        headers = {'Content-Type': 'application/json'}
        if self.api_key:
            headers['Authorization'] = f'Bearer {self.api_key}'
        return headers

    def _dialect(self):
        return _DIALECT.setdefault((self.base_url, self.model), set())

    def _payload(self, messages, tools, options):
        """The request, in whatever dialect this backend has admitted to."""
        quirks = self._dialect()

        payload = {
            'model': self.model,
            # OpenAI wants a replayed tool call's arguments as a JSON
            # string; Ollama wants the object. See `normalise_tool_calls`.
            'messages': normalise_messages(messages, json_arguments=True),
            'stream': True,
            # Not every backend supports this, but those that do report usage
            # on the final frame instead of leaving token counts unknown.
            'stream_options': {'include_usage': True},
        }

        limit = options.get('max_tokens', self.max_tokens)
        if limit:
            payload['max_completion_tokens' if 'max_completion_tokens' in quirks
                    else 'max_tokens'] = limit

        # Only alongside tools, and only once the backend has asked for it.
        # OpenAI's reasoning models refuse function tools on
        # ``/v1/chat/completions`` unless reasoning is explicitly off -- the
        # alternative they name is ``/v1/responses``, a different request and
        # response shape that would be its own provider. Turning reasoning off
        # is a real cost, so it is not paid on turns that have no tools to call
        # and would not have been refused.
        if tools and 'no_reasoning_with_tools' in quirks:
            payload['reasoning_effort'] = 'none'

        # Dropped entirely rather than sent as 1. A model that accepts only its
        # default is a model whose default we should not be restating, and a
        # backend that has no opinion gets the configured value as before.
        if 'fixed_temperature' not in quirks:
            payload['temperature'] = options.get('temperature', self.temperature)

        if tools:
            payload['tools'] = normalise_tools(tools)
        return payload

    def _learn(self, status_code, body, applied=None):
        """Read a refusal for something to change, and change it.

        Returns ``True`` when the request is worth sending again. The backend
        names the parameter and the kind of complaint, so this matches on those
        two rather than on the prose, which is the half vendors reword.
        """
        if status_code != 400:
            return False
        try:
            error = (json.loads(body) or {}).get('error') or {}
        except (json.JSONDecodeError, AttributeError):
            return False

        param = (error.get('param') or '').strip()
        code = (error.get('code') or '').strip()
        quirks = self._dialect()

        if param == 'max_tokens' and code == 'unsupported_parameter':
            learned = 'max_completion_tokens'
        elif param == 'temperature' and code in ('unsupported_value',
                                                 'unsupported_parameter'):
            learned = 'fixed_temperature'
        elif param == 'reasoning_effort':
            # No `code` on this one, so the parameter name is all there is to
            # match on. That is enough: nothing else in the payload would make
            # the server name this field.
            learned = 'no_reasoning_with_tools'
        else:
            return False

        # ``applied`` is what THIS request was built with. The shared set can
        # have moved on since: straight after a restart two requests go out
        # together, both are refused for the same parameter, and the slower
        # one finds the lesson already learned by the faster. That is not
        # "applied and refused again" -- its own payload never had the fix --
        # and treating it as such failed the first concurrent turn after every
        # deploy.
        if learned in (quirks if applied is None else applied):
            # Already applied and refused again: something else is wrong, and
            # re-sending the identical request would loop.
            return False
        if learned in quirks:
            return True

        quirks.add(learned)
        logger.info("%s at %s does not accept %s; using %s from now on",
                    self.model, self.base_url, param, learned)
        return True

    async def stream_chat(self, messages, tools=None, **options):
        timeout = httpx.Timeout(
            self.request_timeout, connect=self.connect_timeout,
            read=self.request_timeout, write=self.connect_timeout,
        )

        waits = 0
        for _ in range(_MAX_ADAPTATIONS + _MAX_RATE_LIMIT_WAITS):
            applied = frozenset(self._dialect())
            payload = self._payload(messages, tools, options)
            try:
                async with httpx.AsyncClient(timeout=timeout) as client:
                    async with client.stream(
                        'POST', f'{self.base_url}/chat/completions',
                        json=payload, headers=self._headers(),
                    ) as response:
                        if response.status_code >= 400:
                            body = (await response.aread()).decode('utf-8', 'replace')
                            if self._learn(response.status_code, body, applied):
                                # Not a retry of a failed call: the call never
                                # ran. Nothing has been yielded yet either, so
                                # re-sending is invisible to the caller.
                                continue
                            # Logged in full. The body is the only place that
                            # says *why*, and swallowing it is what turned a
                            # one-word parameter rename into an opaque
                            # "the model server returned 400".
                            logger.warning(
                                "Model server %s returned %s for %s: %.500s",
                                self.base_url, response.status_code, self.model, body,
                            )
                            if response.status_code == 429:
                                # Rate limiting: the one 4xx the person reading
                                # the reply can do something about, so it is
                                # answered with a time rather than a shrug. A
                                # hosted free tier can be 50 requests a *day*,
                                # which one afternoon of testing spends.
                                wait = retry_after_seconds(response.headers, body)
                                if (wait is not None and wait <= _ABSORB_WAIT
                                        and waits < _MAX_RATE_LIMIT_WAITS):
                                    # Short enough to sit out. Nothing has been
                                    # yielded, so this is invisible to the
                                    # caller -- and a per-minute cap that
                                    # refills in two seconds is not news.
                                    waits += 1
                                    logger.info(
                                        "Rate limited by %s for %.1fs; waiting",
                                        self.base_url, wait,
                                    )
                                    await asyncio.sleep(wait)
                                    continue
                                raise ProviderError(
                                    _rate_limited(wait),
                                    retryable=True,
                                    status_code=429,
                                    retry_after=wait,
                                )
                            raise ProviderError(
                                _unusable(response.status_code),
                                retryable=response.status_code >= 500,
                                status_code=response.status_code,
                            )
                        async for chunk in self._read(response):
                            yield chunk
                        return

            except httpx.TimeoutException:
                raise ProviderError("The assistant took too long to respond.",
                                    retryable=True)
            except httpx.RequestError as exc:
                logger.warning("Model server unreachable at %s: %s", self.base_url, exc)
                raise ProviderError("The assistant is not available right now.",
                                    retryable=True)

        raise ProviderError("The assistant is not available right now.", retryable=True)

    async def _read(self, response):
        # Tool calls arrive in fragments across many frames -- the name in one,
        # the arguments a few characters at a time in the next several -- so
        # they are accumulated by index and emitted once, whole.
        pending_tools = {}
        usage = None
        cut_short = False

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
                if choice.get('finish_reason') == 'length':
                    cut_short = True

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
        elif cut_short:
            # The model ran out of output budget mid-answer. Said, rather than
            # left as a list that simply stops -- which reads as "that is all
            # there is" and is how a partial list gets taken for a whole one.
            yield StreamChunk(type=StreamChunk.TEXT, text=CUT_SHORT_NOTE)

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


def _rate_limited(wait):
    """What to tell somebody who has run into the provider's ceiling.

    Names the wait when it is known. "Try again later" is not something a
    person can act on: later is thirty seconds on a per-minute cap and most of
    a day on a daily one, and the two call for completely different decisions.
    """
    when = humanise_wait(wait)
    if when:
        return f"The assistant has reached its usage limit. Please try again {when}."
    return ("The assistant has reached its usage limit with the model provider. "
            "Please try again shortly.")


def _unusable(status_code):
    """What to say about a failure the reader cannot do anything about.

    "The model server returned 400" is a sentence written for whoever is
    reading the logs, and it was being shown to somebody who had just asked for
    a leave application. It names no cause they could address, suggests no next
    step, and reads like the product is broken -- which, when a 4xx here means
    this service built a malformed request, is true but not theirs to fix.

    The status code stays in the log, where the person who can act on it will
    look. What crosses to the panel says what happened and what to do instead.
    """
    if status_code >= 500:
        return ("The assistant's model service is having trouble. "
                "Please try again in a moment.")
    return ("The assistant could not complete that request. Nothing was "
            "changed. Please try again, or rephrase what you asked for.")
