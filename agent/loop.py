"""One turn, from a question to an answer that is true.

The agent loop. It runs the model, executes whatever tools the model asks for,
feeds the results back, and streams the text — through the grounding gate, so
nothing the ledger cannot support reaches the person asking.

The order of operations is the design, so it is worth reading once:

1. **Resolve access.** One cached call to HRM says what this person may do and
   which locations they may see. If it cannot be resolved, the turn runs with
   no tools and the model is told why — never with an empty permission set,
   which would look like "you may do nothing" and be reported as such.
2. **Resolve capabilities.** The catalogue is filtered against that snapshot in
   Python. This costs no tokens and cannot be argued with.
3. **Route.** The permitted tools are narrowed to the budget's ``max_tools``
   for this message. Relevance only; it narrows a list that is already safe.
4. **Run.** Up to ``max_steps`` tool rounds, then a final round with no tools
   at all, which forces an answer rather than another call.
5. **Gate.** Every sentence is checked against the ledger before it is
   emitted.

Two decisions inside that are easy to get backwards:

**Text is streamed live, including during a tool round.** A model often says
"let me check that" before calling something, and holding that back to see
whether a tool call follows would stall the visible reply for the whole
lookup. The gate makes this safe: if that preamble is a fabrication rather than
a preamble — "I've applied your leave" before any tool ran — it is caught on
the sentence, the gate closes, and the tool round never happens.

**The last round is always toolless.** Without it a model that keeps calling
tools ends the turn having produced no text, and the user gets an empty bubble.
Reserving the final round for an answer means the turn always ends in words.

A word on cost, since the model may be small and self-hosted. The loop does the
absolute minimum of model work: permissions, scoping, argument repair, result
formatting and the honesty checks are all deterministic Python. What reaches
the model is a short system block, the routed handful of tools, the recent
history, and compacted results. Adding the hundredth tool to the catalogue does
not make a turn more expensive — the router still hands over at most
``max_tools``.
"""
import logging

from asgiref.sync import sync_to_async

from authentication.access_client import AccessUnavailable, snapshot_for

from . import prompts
from .budget import budget_for
from .capabilities import resolve
from .context import build_messages
from .grounding import ClaimGate, TurnLedger
from .providers import StreamChunk
from .tools import router
from .tools.executor import execute
from .tools.registry import ToolContext, tool_definitions

logger = logging.getLogger('nexora_ai.agent')

#: Tools offered when a message matches nothing in particular. The two things
#: people ask an HR assistant first, so an unfocused opening question gets a
#: useful answer instead of a shrug.
DEFAULT_TOOLS = ('leave_balance', 'my_leave_requests')


class TurnResult:
    """What a completed turn produced, for the runtime to store."""

    __slots__ = ('text', 'usage', 'ledger', 'suppressed')

    def __init__(self, text='', usage=None, ledger=None, suppressed=None):
        self.text = text
        self.usage = usage
        self.ledger = ledger
        #: The fabricated sentence, if one was caught. Stored on the message so
        #: this is measurable rather than merely logged: "how often does the
        #: configured model try to invent an action" is the number that tells
        #: you whether a model upgrade is overdue.
        self.suppressed = suppressed


class AgentLoop:
    """Produces one reply for one person in one conversation."""

    def __init__(self, provider, user, user_token, conversation):
        self.provider = provider
        self.user = user
        self.user_token = user_token
        self.conversation = conversation
        self.budget = budget_for(provider)

    async def run(self, history, attachments, profile, recent_tools=()):
        """Yield ``{'event': ..., 'data': ...}`` and finish with a TurnResult.

        The final item yielded is always ``{'event': 'result', 'data':
        TurnResult}``; the runtime persists from that rather than accumulating
        deltas itself, so the stored message and the streamed one cannot
        disagree.
        """
        ledger = TurnLedger()
        access, access_error = await self._load_access()

        capabilities = None
        offered = []
        if access is not None:
            capabilities = resolve(access, allow_mutating=self.budget.allow_mutating)
            message_text = history[-1].content if history else ''
            offered = router.select(
                capabilities.allowed, message_text, self.budget,
                recent_names=recent_tools, default_names=DEFAULT_TOOLS,
            )
            ledger.offer(offered)

        messages = self._build_prompt(
            history, attachments, profile, capabilities, offered, access_error,
        )

        gate = ClaimGate(ledger, capabilities)
        context = ToolContext(
            user=self.user,
            user_token=self.user_token,
            conversation_id=str(self.conversation.id),
            access=access,
            company_reference_id=getattr(self.user, 'company_reference_id', None),
        )

        usage = None
        definitions = tool_definitions(
            offered, verbose=self.budget.verbose_tool_descriptions
        )

        for step in range(self.budget.max_steps + 1):
            # The final pass carries no tools, so the model has nothing to do
            # but answer. Without it a tool-happy model ends the turn silent.
            final_pass = step == self.budget.max_steps
            step_tools = None if final_pass else definitions

            calls = []
            async for chunk in self.provider.stream_chat(messages, tools=step_tools):
                if chunk.type == StreamChunk.TEXT:
                    for piece in gate.feed(chunk.text):
                        yield {'event': 'delta', 'data': {'text': piece}}
                    if gate.closed:
                        break
                elif chunk.type == StreamChunk.TOOL_CALLS:
                    calls = chunk.tool_calls or []
                elif chunk.type == StreamChunk.DONE:
                    usage = chunk.usage or usage

            if gate.closed:
                # A fabrication was caught. Stop the whole turn: the rest of an
                # answer built on an invented action is not worth showing, and
                # executing a tool now would make the invented sentence
                # retroactively half-true, which is worse.
                break

            if final_pass or not calls:
                break

            if not self.budget.parallel_tool_calls:
                # A small model asking for three things at once is usually
                # asking for one thing three ways. Honour the first and let the
                # next round pick up anything genuinely needed.
                calls = calls[:1]

            messages.append(self._assistant_tool_turn(calls))

            for call in calls:
                result = await sync_to_async(execute)(
                    call, capabilities, context, self.budget
                )
                ledger.record(call.get('name') or '?', result)
                messages.append(
                    prompts.tool_result_message(call.get('name') or 'tool',
                                                result, self.budget)
                )
                yield {'event': 'tool', 'data': {
                    'name': call.get('name'),
                    'status': result.status,
                    'scope': result.scope_note,
                }}

        for piece in gate.finish():
            yield {'event': 'delta', 'data': {'text': piece}}

        if capabilities is not None:
            logger.info(
                "Turn in %s: tier=%s offered=%s used=%s violations=%s",
                self.conversation.id, self.budget.tier,
                [s.name for s in offered], ledger.tools_used,
                len(ledger.violations),
            )

        yield {'event': 'result', 'data': TurnResult(
            text=gate.emitted,
            usage=usage,
            ledger=ledger,
            suppressed=gate.violation,
        )}

    # -- setup ------------------------------------------------------------

    async def _load_access(self):
        """``(snapshot, error)``. Exactly one of them is set.

        An unreadable snapshot is never turned into an empty one. See
        :mod:`authentication.access_client` -- "we could not ask" and "you may
        do nothing" are opposite statements and the assistant must not confuse
        them in front of a user.
        """
        try:
            snapshot = await sync_to_async(snapshot_for)(
                self.user, user_token=self.user_token
            )
            return snapshot, None
        except AccessUnavailable as exc:
            logger.warning("No access snapshot for %s: %s",
                           getattr(self.user, 'username', '?'), exc)
            return None, str(exc)

    def _build_prompt(self, history, attachments, profile, capabilities,
                      offered, access_error):
        messages = build_messages(
            history, attachments,
            conversation=self.conversation,
            user=self.user,
            profile=profile,
            system=prompts.system_message(self.budget),
        )

        if capabilities is None:
            messages.insert(1, prompts.no_tools_reason_message(access_error))
            return messages

        # After the persona and the identity block, before the conversation:
        # the model should know who it is, who it is talking to and what it can
        # do before it reads what was said, and a long thread must not push any
        # of those out of a small context window.
        insert_at = min(2, len(messages))
        blocks = [prompts.capability_message(capabilities, offered, self.budget)]
        scope = prompts.scope_message(
            capabilities, getattr(self.user, 'company_reference_id', None)
        )
        if scope:
            blocks.append(scope)

        for offset, block in enumerate(blocks):
            messages.insert(insert_at + offset, block)

        return messages

    @staticmethod
    def _assistant_tool_turn(calls):
        """The assistant's own "I am calling these" turn.

        Kept in the message list because most backends reject a tool result
        that does not follow the call it answers -- and because without it the
        model loses track of what it asked for.
        """
        from .providers import ChatMessage

        return ChatMessage(role='assistant', content='', tool_calls=[
            {
                'id': call.get('id') or call.get('name'),
                'type': 'function',
                'function': {
                    'name': call.get('name'),
                    'arguments': call.get('arguments') or {},
                },
            }
            for call in calls
        ])
