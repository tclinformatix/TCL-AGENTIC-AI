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
from datetime import timedelta

from asgiref.sync import sync_to_async
from django.conf import settings
from django.utils import timezone

from authentication.profile_client import profile_for
from conversations.models import Message, PendingInteraction

from . import prompts
from .budget import budget_for
from .compaction import maybe_compact
from .context import build_messages, history_limit
from .grounding import ClaimGate, TurnLedger
from .loop import AgentLoop, TurnResult, ingest_block
from .providers import ChatMessage, ProviderError, StreamChunk, get_provider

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
        offered_last = await self._offered_last_turn()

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
            async for event in loop.run(history, attachments, profile, recent_tools,
                                         message=assistant,
                                         offered_last=offered_last):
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
                # Seconds until it is worth trying again, when the backend
                # said. The sentence already names it; this is for the panel,
                # which can count down rather than making somebody guess.
                'retry_after': exc.retry_after,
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

    async def stream_outcome(self, outcome):
        """Report what a confirmed action did.

        The second half of a two-phase write, from the runtime's side. The write
        has **already happened** by the time this is called, which changes what
        the method is allowed to fail at: it must always produce a message, and
        it must never let a model problem look like an action problem. So the
        Python-written sentence on the outcome is the floor, and the model, if
        it answers, only ever rewords a truth it was handed.

        This is also the one path where "I've submitted your leave request" is a
        supported claim. The ledger is seeded with the real
        :class:`~agent.tools.results.ToolResult` before a token is generated, so
        :class:`~agent.grounding.ClaimGate` certifies the sentence instead of
        suppressing it -- the same machinery, pointed at a turn where the action
        genuinely occurred.
        """
        assistant = await self._create_assistant_message()
        yield {'event': 'start', 'data': {
            'message_id': str(assistant.id),
            'conversation_id': str(self.conversation.id),
        }}

        ledger = TurnLedger()
        if outcome.result is not None:
            ledger.record(outcome.interaction.tool_name, outcome.result)

        # ``outcome`` here is the same word the thread serialiser sends, read
        # off the row the view has already settled, so a card looks the same
        # live as it does when the conversation is reopened tomorrow. `status`
        # cannot carry it: a refused write settles as `answered` as surely as a
        # successful one does.
        yield {'event': 'interaction_resolved', 'data': {
            'interaction_id': str(outcome.interaction.id),
            'status': outcome.status,
            'outcome': outcome.interaction.outcome,
            'wrote': outcome.wrote,
        }}

        started = time.monotonic()

        follow_on = None
        if outcome.follow_on is not None:
            # The flow moved on rather than finishing. Store the next card
            # before narrating it, for the same reason the first one is stored
            # before it is streamed: a button the server cannot resolve is
            # worse than no button.
            follow_on = await self._store_follow_on(outcome.follow_on, assistant)
            if follow_on is not None:
                ledger.record(outcome.follow_on.tool_name, outcome.result)

        if follow_on is None and not outcome.wrote:
            # The model narrates a success. Nothing else.
            #
            # Every other outcome of a click already has an exact sentence,
            # written in Python by the code that knows what happened: declined,
            # expired, already dealt with, or refused by HRM with or without a
            # reason worth repeating. There is nothing for a model to add to
            # any of them, and measurably something to lose.
            #
            # Declining was the first case, and the comment it earned is worth
            # keeping: asked to explain "what went wrong" about an action that
            # did not go wrong, the model reached for the only explanation that
            # fit and told the user it was a text-based assistant with no
            # ability to apply leave -- one bubble under the card it had just
            # offered to apply leave with.
            #
            # A failed write turned out to be the same trap wearing a different
            # coat. Handed an accurate outcome and asked to report it, llama3.2
            # answered "I can help you apply for leave. What type of leave are
            # you trying to apply for?" in 6 of 6 samples -- greeting the user
            # afresh moments after their request had failed, mentioning neither
            # the request nor the failure. Two rounds of rewording the
            # instruction moved that number the wrong way. The sentence was
            # already correct before the model saw it; the only way to keep it
            # correct is not to show it to the model.
            #
            # The write itself is unaffected either way. This decides what the
            # user is told, and being told the truth plainly beats being told
            # something fluent.
            text = outcome.message or "Nothing was changed."
        else:
            text = await self._narrate(outcome, ledger, follow_on=follow_on)

        for piece in _chunks(text):
            yield {'event': 'delta', 'data': {'text': piece}}

        # After the text, like the references below it and for the same reason.
        # The next question in a flow arrives with the sentence that asks it,
        # not several seconds ahead of it.
        if follow_on is not None:
            yield {'event': 'interaction', 'data': follow_on}

        references = list(getattr(outcome.result, 'references', ()) or ())
        if references:
            yield {'event': 'references', 'data': {'items': references}}

        blocks = {'references': references} if references else {}

        # A tool that started reading a document, reached from a click.
        #
        # This was missing, and the way it failed is worth keeping: reading a
        # BOQ is the one flow whose tool runs *only* from a confirmed card --
        # the preview counts the pages and asks, because vision costs money.
        # So `import_boq_document` never goes through `loop.run`, where the
        # `boq_ingest` event was emitted, and the extraction ran perfectly in
        # Celery while the panel showed nothing at all. Four minutes of a blank
        # reply is indistinguishable from a broken feature.
        ingest = ingest_block(outcome.result) if outcome.result else None
        if ingest is not None:
            blocks['boq_ingest'] = ingest
            yield {'event': 'boq_ingest', 'data': ingest}

        result = TurnResult(text=text, ledger=ledger, blocks=blocks)
        await self._complete(assistant, result, text, started)

        yield {'event': 'done', 'data': {
            'message_id': str(assistant.id),
            'content': text,
            'usage': None,
            'tools': ledger.tools_used,
        }}

        destination = _navigation(outcome, references)
        if destination is not None:
            yield {'event': 'navigate', 'data': destination}

    @sync_to_async
    def _store_follow_on(self, interaction, message):
        try:
            row = PendingInteraction.objects.create(
                id=interaction.id,
                conversation=self.conversation,
                message=message,
                user_id=self.user.id,
                kind=interaction.kind,
                payload=interaction.to_payload(),
                tool_name=interaction.tool_name,
                arguments=interaction.arguments,
                stage=interaction.stage,
                option_argument=interaction.option_argument,
                expires_at=timezone.now() + timedelta(
                    seconds=settings.PENDING_INTERACTION_TTL
                ),
            )
        except Exception:
            logger.exception("Could not store a follow-on card in %s",
                             self.conversation.id)
            return None

        payload = row.payload
        payload['expires_at'] = row.expires_at.isoformat()
        return payload

    async def _narrate(self, outcome, ledger, follow_on=None):
        """The model's wording, or ours.

        Ours is not a degraded fallback so much as the specification: it is
        written from the tool result and is always correct. The model is asked
        because "Submitted — 3 days of casual leave from 5 October, now with
        Rahim for approval" reads better than a rendered template, not because
        it knows anything the template does not.
        """
        floor = outcome.message or 'Done.'
        if follow_on is not None and not outcome.message:
            # A card that produced another card. The floor is a plain pointer at
            # the new question, so an unreachable model still leaves the user
            # looking at something answerable rather than at silence above a
            # form.
            floor = follow_on.get('title') or 'One more thing to confirm.'

        try:
            history = await self._load_history()
            profile = await self._load_profile()
        except Exception:
            logger.warning("Could not load context to narrate an outcome",
                           exc_info=True)
            return floor

        messages = build_messages(
            history, [],
            conversation=self.conversation,
            user=self.user,
            profile=profile,
            system=prompts.system_message(budget_for(self.provider)),
        )

        # As a tool turn, not a trailing system one. A system message appended
        # after the conversation leaves the chat template with a role it has
        # nothing to close, and llama3.2 closes it itself by opening its reply
        # with the literal word "assistant". It is also the more honest shape:
        # a tool really did run, and this is its result.
        tool_name = getattr(outcome.interaction, 'tool_name', '') or 'tool'
        instruction = prompts.outcome_message(outcome, follow_on=follow_on)
        messages.append(ChatMessage(
            role='assistant', content='',
            tool_calls=[{'id': 'outcome', 'name': tool_name, 'arguments': {}}],
        ))
        messages.append(ChatMessage(
            role='tool', name=tool_name, content=instruction.content,
            # Matching the id above. OpenAI refuses a tool turn without one.
            tool_call_id='outcome',
        ))

        gate = ClaimGate(ledger)
        pieces = []
        try:
            async for chunk in self.provider.stream_chat(messages, tools=None):
                if chunk.type != StreamChunk.TEXT:
                    continue
                for piece in gate.feed(chunk.text):
                    pieces.append(piece)
                if gate.closed:
                    break
            for piece in gate.finish():
                pieces.append(piece)
        except Exception:
            # The write stands. A model that will not answer must not turn a
            # completed action into an error the user reads as a failure.
            logger.warning("Could not narrate a confirmed outcome", exc_info=True)
            return floor

        written = ''.join(pieces).strip()
        if not written or gate.violation:
            # An empty reply, or one the gate closed. Either way the model has
            # not produced something usable about an action that really
            # happened, and the accurate sentence is the one we already hold.
            return floor
        return written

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
    def _offered_last_turn(self):
        """The last tools that were genuinely on the table, used or not.

        The set that matters when a turn asked a question rather than acting. A
        write tool asks before it runs, so it is routinely offered and not
        called -- and the user's answer, "250000000", carries nothing the
        router can score. Without this the answer to the assistant's own
        question reaches the model with no tools at all, and the only thing it
        can do is ask the same question again.

        **The most recent non-empty list, not simply the previous turn's.**
        That was the first version and it broke on the two-turn case, which is
        the common one: turn 1 offers `create_project` and asks what "25 crore"
        is in figures; turn 2 gets `250000000`, is offered nothing, and asks
        again; turn 3 then inherits turn 2's emptiness and the user is in a
        loop the assistant started. One barren turn must not sever it.

        The depth is not what bounds this -- `router._is_an_answer` is. A
        message with a subject of its own gets nothing from these names however
        recently they were offered.
        """
        rows = (
            Message.objects
            .filter(conversation=self.conversation, role=Message.Role.ASSISTANT)
            .exclude(grounding__isnull=True)
            .order_by('-created_at')
            .values_list('grounding', flat=True)[:RECENT_TOOL_LOOKBACK]
        )
        for record in rows:
            offered = (record or {}).get('tools_offered') or ()
            if offered:
                return tuple(offered)
        return ()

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
        """This message's files, then the conversation's earlier ones.

        Earlier ones are marked ``earlier`` so the prompt can say which is
        which and the router can tell "sent a file with this message" from
        "sent one a while ago". They used to be absent altogether: a file was
        visible on the turn it arrived with and never again, so "explain it"
        one message later was answered with "please attach it here".
        """
        from conversations.models import Attachment
        from conversations.tasks import ensure_extracted

        if user_message is None:
            return []

        current = [ensure_extracted(a) for a in user_message.attachments.all()]
        for attachment in current:
            attachment.earlier = False

        keep = getattr(settings, 'NEXORA_AI_CARRIED_ATTACHMENTS', 6)
        earlier = list(
            Attachment.objects
            .filter(conversation=self.conversation, message__isnull=False)
            .exclude(message=user_message)
            .order_by('-created_at')[:keep]
        )
        for attachment in earlier:
            ensure_extracted(attachment)
            attachment.earlier = True

        return current + earlier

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

        # The cards and links this turn produced. Stored even when the text was
        # suppressed: a card that was raised exists whether or not the sentence
        # introducing it survived the gate, and the row is what a click resolves
        # against.
        assistant.blocks = (result.blocks or None) if result else None

        usage = result.usage if result else None
        if usage:
            assistant.prompt_tokens = usage.prompt_tokens
            assistant.completion_tokens = usage.completion_tokens

        assistant.save(update_fields=[
            'content', 'status', 'completed_at', 'latency_ms',
            'prompt_tokens', 'completion_tokens', 'tool_calls', 'grounding',
            'blocks',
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



def _navigation(outcome, references):
    """Where to take the user, or ``None`` -- which is the usual answer.

    Three conditions, and dropping any one of them produces a redirect
    somebody will rightly call a bug:

    * **the write happened.** ``wrote`` is the runtime's only word for that. A
      declined card, an expired one and a refused write all settle as
      ``answered`` too, and none of them made a record.
    * **the flow finished.** A follow-on card means the next question is on
      screen; navigating away from a question is how a flow gets abandoned
      halfway.
    * **there is a record to look at**, not a list -- ``links.reference``
      marks those, and only the project-management detail pages set it.

    The href is Python-authored and relative, from :mod:`agent.links`, so the
    frontend rule that model output is never rendered as markup is untouched:
    what it follows is a structured reference this service built from an id
    ERP returned.
    """
    if not outcome.wrote or outcome.follow_on is not None:
        return None
    delay = getattr(settings, 'NEXORA_AI_NAVIGATE_DELAY_MS', 2500)
    if not delay:
        return None
    for link in references:
        if isinstance(link, dict) and link.get('record') and link.get('href'):
            return {'href': link['href'],
                    'label': link.get('label') or 'Open it',
                    'delay_ms': delay}
    return None


def _chunks(text, size=48):
    """Deliver a written sentence in pieces, so it renders like a reply.

    The narration is produced whole -- it is gated before the user sees any of
    it, because a claim about a completed write has to be judged against the
    ledger in full. Emitting it as one delta would make a confirmed action land
    with a visible jolt next to every other reply in the thread, which reads as
    a different kind of message rather than the same assistant answering.
    """
    for start in range(0, len(text), size):
        yield text[start:start + size]
