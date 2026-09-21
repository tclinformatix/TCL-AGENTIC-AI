"""Producing one reply.

The thin part of the agent, still, and more so than before: it owns the
message rows and the lifecycle of a generation, and it delegates the thinking
to :mod:`agent.loop`. The split is worth keeping — persistence has to be right
about transactions and disconnects, the loop has to be right about permissions
and truthfulness, and those are different kinds of care.

What happens here, and why each of them is here rather than somewhere else:

* **The assistant's row exists before its text does.** Created up front so the
  browser has something to attach a stream to, and so a generation that dies
  halfway leaves a record rather than nothing.
* **A disconnect is not a loss.** If the reader goes away mid-stream the
  partial text is saved and the turn is marked cancelled. Half an answer is
  still worth reading, and the model has already been paid for it.
* **The model is told who is asking.** Every turn carries a short block naming
  the caller and their role (:mod:`agent.identity`), served from cache so it
  costs nothing per turn.
* **What the turn actually did is stored beside what it said.** The tool calls,
  their outcomes, and any fabricated sentence the grounding gate suppressed all
  land on the message row. That last one is the number worth watching: it says
  how often the configured model tries to invent an action, which is how you
  find out that a model upgrade is overdue before a user does.
"""
import logging
import time

from asgiref.sync import sync_to_async
from django.utils import timezone

from authentication.profile_client import profile_for
from conversations.models import Message

from .compaction import maybe_compact
from .context import history_limit
from .loop import AgentLoop
from .providers import ProviderError, get_provider

logger = logging.getLogger('nexora_ai.agent')

#: How many recent turns to scan for tools already used in this conversation.
#: Feeds the router's continuity bonus -- "and last month?" carries none of the
#: words that chose the tool the first time.
RECENT_TOOL_LOOKBACK = 6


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
        recent_tools = await self._recent_tools()

        loop = AgentLoop(
            provider=self.provider,
            user=self.user,
            user_token=self.user_token,
            conversation=self.conversation,
        )

        started = time.monotonic()
        result = None
        partial = []

        try:
            async for event in loop.run(history, attachments, profile, recent_tools):
                if event['event'] == 'result':
                    result = event['data']
                    continue
                if event['event'] == 'delta':
                    # Kept so a disconnect still saves what was shown. The
                    # loop's own TurnResult is authoritative when the turn
                    # completes; this is only for the paths where it does not.
                    partial.append(event['data']['text'])
                yield event

        except ProviderError as exc:
            await self._fail(assistant, exc, ''.join(partial), started)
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
            await self._cancel(assistant, ''.join(partial), started)
            raise

        except Exception as exc:
            logger.exception("Generation failed in conversation %s", self.conversation.id)
            await self._fail(assistant, exc, ''.join(partial), started)
            yield {'event': 'error', 'data': {
                'message': 'Something went wrong while answering.',
                'retryable': True,
                'message_id': str(assistant.id),
            }}
            return

        await self._complete(assistant, result, ''.join(partial), started)
        yield {'event': 'done', 'data': {
            'message_id': str(assistant.id),
            'content': assistant.content,
            'usage': result.usage.to_dict() if result and result.usage else None,
            'tools': result.ledger.tools_used if result and result.ledger else [],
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
    def _recent_tools(self):
        """Tool names used in the last few turns of this conversation.

        Only the names, and only for routing. Nothing here is evidence: a tool
        that ran three turns ago proves nothing about this turn, and the
        grounding ledger is per-turn for exactly that reason.
        """
        rows = (
            Message.objects
            .filter(conversation=self.conversation, role=Message.Role.ASSISTANT)
            .exclude(grounding__isnull=True)
            .order_by('-created_at')
            .values_list('grounding', flat=True)[:RECENT_TOOL_LOOKBACK]
        )
        names = []
        for record in rows:
            for call in (record or {}).get('calls') or []:
                if call.get('tool') and call['tool'] not in names:
                    names.append(call['tool'])
        return tuple(names)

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
    def _complete(self, assistant, result, partial, started):
        assistant.content = result.text if result else partial
        assistant.status = Message.Status.COMPLETE
        assistant.completed_at = timezone.now()
        assistant.latency_ms = int((time.monotonic() - started) * 1000)

        if result and result.ledger:
            record = result.ledger.to_log()
            if result.suppressed:
                record['suppressed'] = result.suppressed
            assistant.grounding = record
            # Kept in the existing column as well, in the shape the frontend
            # and the compaction task already understand.
            assistant.tool_calls = record['calls'] or None

        usage = result.usage if result else None
        if usage:
            assistant.prompt_tokens = usage.prompt_tokens
            assistant.completion_tokens = usage.completion_tokens

        assistant.save(update_fields=[
            'content', 'status', 'completed_at', 'latency_ms',
            'prompt_tokens', 'completion_tokens', 'tool_calls', 'grounding',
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
