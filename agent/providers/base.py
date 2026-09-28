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
import base64
import json
import logging
import math
import re
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Optional

logger = logging.getLogger('nexora_ai.agent')


class ProviderError(Exception):
    """The model backend could not produce an answer.

    ``retryable`` separates "the box is busy, ask again" from "the request was
    wrong, asking again will fail the same way". The runtime surfaces the
    difference to the user, because those need different words.

    ``retry_after`` is how long until it is worth trying again, in seconds,
    when the backend said. "Try again later" is not an answer anybody can act
    on -- later is thirty seconds on a per-minute cap and most of a day on a
    daily one, and a person told the vague version either gives up on something
    that would have worked in a moment, or sits refreshing something that will
    not work again today.
    """

    def __init__(self, message, retryable=False, status_code=None,
                 retry_after=None):
        self.message = message
        self.retryable = retryable
        self.status_code = status_code
        self.retry_after = retry_after
        super().__init__(message)


@dataclass
class ChatMessage:
    """One turn, in the shape providers agree on.

    ``content`` is a string for every ordinary turn, and a **list of parts**
    for a turn that carries something other than text -- today, a page image
    on its way to a vision model::

        ChatMessage(role='user', content=[
            {'type': 'text', 'text': 'Transcribe this BOQ page.'},
            image_part(png_bytes),
        ])

    Both shapes travel untouched to the backend, and that is the whole of the
    decision. Flattening a list to a string here would be the tidier-looking
    option and it would silently drop the image: the request would still be
    well-formed, the model would still answer, and it would answer about
    nothing -- a failure with no error anywhere to find it by. A provider that
    cannot carry parts must say so out loud instead (see
    :func:`text_of`, which the text-only backends use).
    """

    role: str
    content: Any = ''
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


def image_part(png_bytes, detail='high'):
    """One page image, as a content part.

    Built here rather than in the ingestion pipeline so the data-URI spelling
    lives in one place: it is the sort of string that is wrong in a way nothing
    reports, and a second copy of it would drift.

    ``detail='high'`` is deliberate and it is the expensive choice. A BOQ page
    is a dense table of small digits, and at ``'low'`` the model is handed a
    downsampled image in which 4,728.82 and 4,723.82 are the same picture. A
    wrong rate that looks right is worth more than the tokens saved.
    """
    encoded = base64.b64encode(png_bytes).decode('ascii')
    return {
        'type': 'image_url',
        'image_url': {'url': f'data:image/png;base64,{encoded}', 'detail': detail},
    }


def text_of(content):
    """The text in ``content``, whether it is a string or a list of parts.

    For backends that cannot carry parts. It returns the text and **loses the
    images**, which is only ever correct when the caller has already decided
    this backend is not being asked to look at one.
    """
    if isinstance(content, str):
        return content
    if not isinstance(content, (list, tuple)):
        return '' if content is None else str(content)
    pieces = []
    for part in content:
        if isinstance(part, str):
            pieces.append(part)
        elif isinstance(part, dict) and part.get('type') == 'text':
            pieces.append(part.get('text') or '')
    return '\n'.join(piece for piece in pieces if piece)


def has_image(content):
    """Does this content carry something a text-only backend would silently drop?"""
    if not isinstance(content, (list, tuple)):
        return False
    return any(
        isinstance(part, dict) and part.get('type') not in (None, 'text')
        for part in content
    )


def flatten_to_text(wire):
    """Wire messages with every ``content`` reduced to a string.

    For the text-only backends. A message that carries only text flattens with
    nothing lost; a message carrying an image cannot be sent to a backend that
    has no way to receive one, so this **raises** rather than quietly posting a
    prompt about an image the model was never shown.

    Raising is the point. The failure this prevents is the expensive kind: a
    model that answers fluently and confidently about a document it did not
    see, which reads as a bad model rather than as a misconfiguration, and
    which §3d exists to keep out of this service.
    """
    flattened = []
    for row in wire:
        content = row.get('content')
        if has_image(content):
            raise ProviderError(
                "This backend cannot accept images. Reading a document needs a "
                "vision-capable model -- set LLM_VISION_MODEL, or point "
                "LLM_PROVIDER at a backend that supports one.",
                retryable=False,
            )
        if not isinstance(content, str):
            row = dict(row)
            row['content'] = text_of(content)
        flattened.append(row)
    return flattened


def normalise_messages(messages, json_arguments=False):
    """Accept dicts or :class:`ChatMessage` and return wire dicts.

    Call sites build messages both ways -- the runtime uses the dataclass, tests
    and tools find dicts easier. Converting in one place keeps every provider
    from having to handle both.

    ``json_arguments`` picks the dialect for a replayed tool call; see
    :func:`normalise_tool_calls`.
    """
    wire = []
    for message in messages:
        row = message.to_dict() if isinstance(message, ChatMessage) else dict(message)
        if row.get('tool_calls'):
            row['tool_calls'] = normalise_tool_calls(row['tool_calls'], json_arguments)
        wire.append(row)
    return wire


def normalise_tool_calls(calls, json_arguments=False):
    """The assistant's "I am calling these" turn, in wire shape.

    Two things are fixed here, and both are the same mistake
    :func:`normalise_tools` exists to prevent -- a shape assembled at the call
    site, correct for the backend that happened to be configured.

    **The envelope.** ``agent.loop`` builds the nested
    ``{'type': 'function', 'function': {...}}`` form and ``agent.runtime``
    builds a flat ``{'id', 'name', 'arguments'}`` one. Both are accepted here
    and both leave nested, so neither call site has to know.

    **The arguments.** OpenAI requires them as a **JSON string** and rejects the
    request outright -- ``Invalid type for 'messages[6].tool_calls[0].function
    .arguments': expected a string, but got an object`` -- while Ollama's native
    ``/api/chat`` wants the object. This is not cosmetic and it is not rare: it
    fires on the second round of any turn that used a tool, so on OpenAI every
    single lookup would fail after the tool returned, which is every useful
    turn the assistant has.
    """
    wire = []
    for call in calls or []:
        if not isinstance(call, dict):
            continue
        inner = call.get('function') if isinstance(call.get('function'), dict) else call
        if not (inner.get('name') or '').strip():
            # A call with no name is not a call. Backends split on what they do
            # with one: OpenAI refuses the entire request (`Invalid
            # 'messages[9].tool_calls[0].function.name': empty string`), taking
            # the turn down, while Ollama accepts it and registers a function
            # called `''` for the model to call. Dropped here so neither
            # happens, and logged, because reaching this means something
            # upstream built a tool call out of something that was not one.
            logger.warning("Dropping a tool call with no name: %.120s", call)
            continue
        arguments = inner.get('arguments')
        if arguments is None:
            arguments = {}
        if json_arguments and not isinstance(arguments, str):
            arguments = json.dumps(arguments)
        elif not json_arguments and isinstance(arguments, str):
            # The other direction, for completeness: a call round-tripped
            # through an OpenAI-shaped store must not reach Ollama as a string.
            try:
                arguments = json.loads(arguments)
            except (TypeError, ValueError):
                arguments = {}
        name = inner.get('name') or ''
        wire.append({
            'id': call.get('id') or inner.get('id') or name,
            'type': 'function',
            'function': {'name': name, 'arguments': arguments},
        })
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


# -- rate limits --------------------------------------------------------------

#: ``1h2m3.5s``, ``120ms``, ``28m48s``, ``0s`` -- the shape OpenAI uses in its
#: ``x-ratelimit-reset-*`` headers and inside its own refusal text.
_DURATION = re.compile(
    r'(?:(?P<h>\d+(?:\.\d+)?)h)?'
    r'(?:(?P<m>\d+(?:\.\d+)?)m(?!s))?'
    r'(?:(?P<s>\d+(?:\.\d+)?)s)?'
    r'(?:(?P<ms>\d+(?:\.\d+)?)ms)?',
    re.IGNORECASE,
)


def parse_duration(text):
    """Seconds from ``28m48s``-style text, or ``None``.

    Deliberately strict about ``m`` versus ``ms``: read the wrong way round,
    ``120ms`` becomes two minutes, and the user is told to come back after
    lunch for a limit that cleared before they finished reading.
    """
    if text is None:
        return None
    match = _DURATION.fullmatch(str(text).strip())
    if match is None or not any(match.groupdict().values()):
        return None
    parts = {key: float(value) for key, value in match.groupdict().items() if value}
    return (parts.get('h', 0) * 3600 + parts.get('m', 0) * 60
            + parts.get('s', 0) + parts.get('ms', 0) / 1000)


def retry_after_seconds(headers=None, body=''):
    """How long until this request is worth making again, in seconds.

    Three sources, most authoritative first. ``Retry-After`` is the HTTP
    standard and is trusted when present. ``x-ratelimit-reset-requests`` is
    OpenAI's own countdown to the next free slot. Failing both, the refusal
    text itself usually carries "Please try again in 28m48s", which is the only
    source when a proxy has eaten the headers.

    Returns ``None`` when nothing said, which the caller must treat as "unknown"
    rather than as "immediately" -- guessing short here is how a client hammers
    a backend that has just asked it to stop.
    """
    headers = headers or {}
    lookup = {str(key).lower(): value for key, value in dict(headers).items()}

    raw = lookup.get('retry-after')
    if raw is not None:
        try:
            return max(0.0, float(str(raw).strip()))
        except (TypeError, ValueError):
            # The header also allows an HTTP date. Rare from these APIs, and
            # not worth a parser: fall through to the countdown headers.
            pass

    for header in ('x-ratelimit-reset-requests', 'x-ratelimit-reset-tokens'):
        seconds = parse_duration(lookup.get(header))
        if seconds:
            return seconds

    found = re.search(r'try again in\s+([0-9hms.]+)', str(body or ''), re.IGNORECASE)
    if found:
        # The sentence ends after the duration, and the full stop is inside the
        # match because `.` is a legal character mid-duration ("4.412s").
        return parse_duration(found.group(1).rstrip('.'))
    return None


def humanise_wait(seconds):
    """"in about 29 minutes", for putting in a sentence.

    Rounded up, never down. Told "in 28 minutes" for a 28m48s wait, somebody
    comes back early, is refused again, and now distrusts the number as well as
    the assistant.
    """
    if seconds is None:
        return ''
    if seconds <= 5:
        return 'in a few seconds'
    if seconds < 90:
        return f'in about {int(math.ceil(seconds / 5.0) * 5)} seconds'
    minutes = int(math.ceil(seconds / 60.0))
    if minutes < 60:
        return f'in about {minutes} minute{"s" if minutes != 1 else ""}'
    hours = int(math.ceil(minutes / 60.0))
    return f'in about {hours} hour{"s" if hours != 1 else ""}'
