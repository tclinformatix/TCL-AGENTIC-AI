"""A provider that invents no text and calls nothing.

Used by the test suite and by anyone who wants to exercise the transport --
the SSE plumbing, the persistence, the frontend animation -- without a model
server running. It streams the user's own last message back a word at a time,
which is enough to prove every layer between the browser and here.

Never selected by accident: it is only used when ``LLM_PROVIDER=echo``.
"""
from .base import LLMProvider, StreamChunk, Usage, flatten_to_text, normalise_messages


class EchoProvider(LLMProvider):

    name = 'echo'

    async def stream_chat(self, messages, tools=None, **options):
        wire = flatten_to_text(normalise_messages(messages))
        last_user = next(
            (m.get('content', '') for m in reversed(wire) if m.get('role') == 'user'),
            '',
        )
        reply = f"Echo: {last_user}" if last_user else "Echo: (nothing to say)"

        for index, word in enumerate(reply.split(' ')):
            yield StreamChunk(
                type=StreamChunk.TEXT,
                text=word if index == 0 else f' {word}',
            )

        yield StreamChunk(
            type=StreamChunk.DONE,
            usage=Usage(prompt_tokens=len(wire), completion_tokens=len(reply.split())),
        )

    async def health(self):
        return {'ok': True, 'provider': self.name, 'model': self.model}
