"""Producing one reply.

The thin part of the agent, on purpose. It assembles context, asks the
provider, streams what comes back, and records what happened. There is no tool
loop yet -- that is the agentic work, and it lands here, between the provider
returning ``TOOL_CALLS`` and the next request going out.

Two things it does that are easy to leave out and expensive to add later:

* **The assistant's row exists before its text does.** Created up front so the
  browser has something to attach a stream to, and so a generation that dies
  halfway leaves a record rather than nothing.
* **A disconnect is not a loss.** If the reader goes away mid-stream the
  partial text is saved and the turn is marked cancelled. Half an answer is
  still worth reading, and the model has already been paid for it.
* **The model is told who is asking.** Every turn carries a short block naming
  the caller and their role (:mod:`agent.identity`), served from cache so it
  costs nothing per turn. It is loaded here rather than at the view, because
  the non-streaming endpoint and Celery go through this same method and would
  otherwise each need to remember to do it.
"""
import logging
import time

from asgiref.sync import sync_to_async
from django.utils import timezone

from authentication.profile_client import profile_for
from conversations.models import Message

from .compaction import maybe_compact
from .context import build_messages, history_limit
from .providers import ProviderError, StreamChunk, get_provider

logger = logging.getLogger('nexora_ai.agent')


class AgentRuntime:
    """Answers one message in one conversation, for one person."""

    def __init__(self, conversation, user, user_token=None, provider=None):
        self.conversation = conversation
        self.user = user
        self.user_token = user_token
        self.provider = provider or get_provider()

    async def stream(self, user_message):
        """Yield events for the SSE view.

        Each event is ``{'event': name, 'data': dict}``. The view is
        responsible for framing them; nothing here knows about SSE, so the same
        runtime serves the non-streaming endpoint and, later, Celery.
        """
        assistant = await self._create_assistant_message()
        yield {'event': 'start', 'data': {
            'message_id': str(assistant.id),
            'conversation_id': str(self.conversation.id),
        }}

        history = await self._load_history()
        attachments = await self._load_attachments(user_message)
        profile = await self._load_profile()
        messages = build_messages(
            history, attachments, conversation=self.conversation,
            user=self.user, profile=profile,
        )

        parts = []
        usage = None
        started = time.monotonic()

        try:
            async for chunk in self.provider.stream_chat(messages):
                if chunk.type == StreamChunk.TEXT:
                    parts.append(chunk.text)
                    yield {'event': 'delta', 'data': {'text': chunk.text}}
                elif chunk.type == StreamChunk.TOOL_CALLS:
                    # Where the agent loop attaches. Until it exists, a model
                    # asking for a tool is recorded and otherwise ignored --
                    # never silently executed.
                    logger.info(
                        "Model requested tools that are not enabled yet: %s",
                        [c.get('name') for c in chunk.tool_calls],
                    )
                elif chunk.type == StreamChunk.DONE:
                    usage = chunk.usage

        except ProviderError as exc:
            await self._fail(assistant, exc, ''.join(parts), started)
            yield {'event': 'error', 'data': {
                'message': exc.message,
                'retryable': exc.retryable,
                'message_id': str(assistant.id),
            }}
            return

        except GeneratorExit:
            # The reader disconnected. Keep what was produced, then let the
            # exception continue -- swallowing it here would leave the response
            # half-closed.
            await self._cancel(assistant, ''.join(parts), started)
            raise

        except Exception as exc:
            logger.exception("Generation failed in conversation %s", self.conversation.id)
            await self._fail(assistant, exc, ''.join(parts), started)
            yield {'event': 'error', 'data': {
                'message': 'Something went wrong while answering.',
                'retryable': True,
                'message_id': str(assistant.id),
            }}
            return

        await self._complete(assistant, ''.join(parts), usage, started)
        yield {'event': 'done', 'data': {
            'message_id': str(assistant.id),
            'content': assistant.content,
            'usage': usage.to_dict() if usage else None,
        }}

    # -- persistence ------------------------------------------------------
    # All wrapped: this runs inside an async view, and Django's ORM is not
    # async-safe. sync_to_async hands each one to a thread.

    @sync_to_async
    def _create_assistant_message(self):
        return Message.objects.create(
            conversation=self.conversation,
            role=Message.Role.ASSISTANT,
            content='',
            status=Message.Status.STREAMING,
            provider=self.provider.name,
            model=self.provider.model,
        )

    @sync_to_async
    def _load_history(self):
        """The recent turns, oldest-first.

        Only what the summary does not already cover: anything at or before
        ``summary_through`` is represented by ``conversation.summary``, and
        replaying it as well would pay for the same content twice.

        Sliced in the database and reversed in Python -- ``[:N]`` on an
        ascending order would take the *oldest* N, which is the opposite of
        what a conversation needs.
        """
        queryset = (
            Message.objects
            .filter(conversation=self.conversation)
            .exclude(status=Message.Status.STREAMING)
        )
        if self.conversation.summary_through:
            queryset = queryset.filter(created_at__gt=self.conversation.summary_through)

        rows = list(queryset.order_by('-created_at')[:history_limit()])
        rows.reverse()
        return rows

    @sync_to_async
    def _load_profile(self):
        """Who is asking, from cache if at all possible.

        Almost always a dict lookup: the profile is cached for hours, and
        ``conversations.tasks.warm_user_profile`` fills that cache when the
        panel is opened, well before anyone has finished typing. The uncached
        path is one tightly timed-out, un-retried call to HRM, and it cannot
        fail the turn -- ``profile_for`` swallows everything and returns None,
        which just means a shorter identity block.
        """
        return profile_for(self.user, user_token=self.user_token)

    @sync_to_async
    def _load_attachments(self, user_message):
        if user_message is None:
            return []
        return list(user_message.attachments.all())

    @sync_to_async
    def _complete(self, assistant, content, usage, started):
        assistant.content = content
        assistant.status = Message.Status.COMPLETE
        assistant.completed_at = timezone.now()
        assistant.latency_ms = int((time.monotonic() - started) * 1000)
        if usage:
            assistant.prompt_tokens = usage.prompt_tokens
            assistant.completion_tokens = usage.completion_tokens
        assistant.save(update_fields=[
            'content', 'status', 'completed_at', 'latency_ms',
            'prompt_tokens', 'completion_tokens',
        ])
        # Two messages: the user's and this one. Counted here rather than in a
        # signal so the number moves once per completed turn, not once per row.
        self.conversation.touch(assistant.completed_at, messages_added=2)
        maybe_compact(self.conversation)

    @sync_to_async
    def _fail(self, assistant, exc, partial, started):
        assistant.content = partial
        assistant.status = Message.Status.FAILED
        assistant.error = str(getattr(exc, 'message', exc))[:2000]
        assistant.completed_at = timezone.now()
        assistant.latency_ms = int((time.monotonic() - started) * 1000)
        assistant.save(update_fields=[
            'content', 'status', 'error', 'completed_at', 'latency_ms',
        ])

    @sync_to_async
    def _cancel(self, assistant, partial, started):
        assistant.content = partial
        assistant.status = Message.Status.CANCELLED
        assistant.completed_at = timezone.now()
        assistant.latency_ms = int((time.monotonic() - started) * 1000)
        assistant.save(update_fields=[
            'content', 'status', 'completed_at', 'latency_ms',
        ])
