"""The contract every language model backend satisfies.

Nothing above this module knows which model is running or where. The runtime
asks a provider for a stream of chunks; the provider translates that into
whatever its backend speaks. Swapping a self-hosted Ollama for a hosted API is
therefore an ``LLM_PROVIDER`` change in .env, not a code change -- which is the
whole reason this layer exists rather than the HTTP call being made inline.

The interface is deliberately small. Every backend worth supporting can express
these three things, and anything larger would end up shaped like whichever
backend was implemented first.
"""
import abc
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Optional


class ProviderError(Exception):
    """The model backend could not produce an answer.

    ``retryable`` separates "the box is busy, ask again" from "the request was
    wrong, asking again will fail the same way". The runtime surfaces the
    difference to the user, because those need different words.
    """

    def __init__(self, message, retryable=False, status_code=None):
        self.message = message
        self.retryable = retryable
        self.status_code = status_code
        super().__init__(message)


@dataclass
class ChatMessage:
    """One turn, in the shape providers agree on."""

    role: str
    content: str = ''
    tool_calls: Optional[list] = None
    tool_call_id: Optional[str] = None
    name: Optional[str] = None

    def to_dict(self):
        data = {'role': self.role, 'content': self.content}
        if self.tool_calls:
            data['tool_calls'] = self.tool_calls
        if self.tool_call_id:
            data['tool_call_id'] = self.tool_call_id
        if self.name:
            data['name'] = self.name
        return data


@dataclass
class Usage:
    """Token counts, when the backend reports them."""

    prompt_tokens: Optional[int] = None
    completion_tokens: Optional[int] = None

    def to_dict(self):
        return {
            'prompt_tokens': self.prompt_tokens,
            'completion_tokens': self.completion_tokens,
        }


@dataclass
class StreamChunk:
    """One piece of a streamed reply.

    ``TEXT`` chunks carry visible text and arrive many times. ``TOOL_CALLS``
    arrives at most once per turn, when the model wants to act rather than
    answer. ``DONE`` arrives exactly once and carries the usage totals.
    """

    TEXT = 'text'
    TOOL_CALLS = 'tool_calls'
    DONE = 'done'

    type: str
    text: str = ''
    tool_calls: list = field(default_factory=list)
    usage: Optional[Usage] = None
    raw: Optional[dict] = None


class LLMProvider(abc.ABC):
    """A language model backend."""

    #: The name used in ``LLM_PROVIDER``.
    name = ''

    def __init__(self, model, base_url='', api_key='', connect_timeout=10,
                 request_timeout=180, temperature=0.2, max_tokens=1024):
        self.model = model
        self.base_url = (base_url or '').rstrip('/')
        self.api_key = api_key
        self.connect_timeout = connect_timeout
        self.request_timeout = request_timeout
        self.temperature = temperature
        self.max_tokens = max_tokens

    @abc.abstractmethod
    async def stream_chat(self, messages, tools=None, **options) -> AsyncIterator[StreamChunk]:
        """Yield :class:`StreamChunk` objects as the model produces them.

        Async because the SSE view is async: a synchronous generator here would
        block the event loop for the whole generation, which on a single worker
        means one user's answer stops everyone else's.
        """
        raise NotImplementedError

    async def complete(self, messages, tools=None, **options):
        """The whole reply at once.

        Implemented once, here, by draining :meth:`stream_chat`. A backend with
        a genuinely cheaper non-streaming path may override it; most do not
        have one, and this keeps them from having to pretend.
        """
        text_parts = []
        tool_calls = []
        usage = None
        async for chunk in self.stream_chat(messages, tools=tools, **options):
            if chunk.type == StreamChunk.TEXT:
                text_parts.append(chunk.text)
            elif chunk.type == StreamChunk.TOOL_CALLS:
                tool_calls = chunk.tool_calls
            elif chunk.type == StreamChunk.DONE:
                usage = chunk.usage
        return StreamChunk(
            type=StreamChunk.DONE,
            text=''.join(text_parts),
            tool_calls=tool_calls,
            usage=usage,
        )

    @abc.abstractmethod
    async def health(self) -> dict:
        """Whether the backend is reachable, for ``/health/``."""
        raise NotImplementedError

    def describe(self):
        return {'provider': self.name, 'model': self.model, 'base_url': self.base_url}


def normalise_messages(messages):
    """Accept dicts or :class:`ChatMessage` and return wire dicts.

    Call sites build messages both ways -- the runtime uses the dataclass, tests
    and tools find dicts easier. Converting in one place keeps every provider
    from having to handle both.
    """
    wire = []
    for message in messages:
        wire.append(message.to_dict() if isinstance(message, ChatMessage) else dict(message))
    return wire


def normalise_tools(tools):
    """Wrap tool definitions in the envelope every backend expects.

    :meth:`agent.tools.registry.ToolSpec.definition` emits the *inner* object --
    ``{name, description, parameters}`` -- because that is the part a tool
    genuinely has an opinion about. Both wire protocols in use want it nested
    under an OpenAI-style ``{'type': 'function', 'function': {...}}`` envelope,
    Ollama's native ``/api/chat`` included.

    This exists in one place for the same reason :func:`normalise_messages`
    does, and with more cause. When each provider wrapped its own, one of them
    stopped: Ollama accepts a malformed tool **without an error**, registers it
    under an empty name, and the model then calls a function called ``''``.
    Nothing raises. The turn just quietly loses the ability to do anything, and
    the reply that comes back is a plausible-sounding suggestion that the user
    go and look it up themselves -- which is indistinguishable, from the
    outside, from a model too small to use tools at all.
    """
    return [{'type': 'function', 'function': tool} for tool in tools]
