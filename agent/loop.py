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
from datetime import timedelta

from asgiref.sync import sync_to_async
from django.conf import settings

from authentication.access_client import AccessUnavailable, snapshot_for

from . import prompts
from .budget import Tier, budget_for
from .capabilities import resolve
from .context import build_messages, carried_findings, proposed_cards
from .evidence import completion
from .evidence.facts import build_facts
from .grounding import ClaimGate, FigureCheck, TurnLedger, collect_known_values
from .intent import policy
from .intent.interpreter import interpret
from .providers import StreamChunk
from .tools import router
from .tools.executor import execute
from .tools.registry import ToolContext, get_tool, tool_definitions
from .tools.results import Status, refused
from .work.state import empty as empty_work_state
from .work.state import merge as merge_work_state

#: How many prior turns the interpreter is shown, as (role, text) pairs.
#: Enough to judge "continues_work" and an elliptical follow-up against,
#: deliberately far short of the full history this turn's prompt carries --
#: the interpreter is answering "what is this message about", not
#: summarising the thread.
_INTERPRETER_CONTEXT_TURNS = 8

logger = logging.getLogger('nexora_ai.agent')

def _has_new_file(attachments):
    """Did this message itself arrive with a file?"""
    return any(not getattr(a, 'earlier', False) for a in (attachments or ()))


def _interpreter_notes(carried, cards, work_state):
    """Short context for the interpreter, beyond the last few messages."""
    notes = []
    state = work_state or {}
    if state.get('outcome'):
        notes.append(f"What this conversation has been working on: {state['outcome']}")
    if state.get('pending_question'):
        notes.append(
            f"The assistant's last turn was waiting on: {state['pending_question']}. "
            f"A short reply now is most likely the answer to that."
        )
    if cards is not None:
        notes.append(cards.content[-1500:])
    if carried is not None:
        notes.append(carried.content[-1500:])
    return notes


class TurnResult:
    """What a completed turn produced, for the runtime to store."""

    __slots__ = ('text', 'usage', 'ledger', 'suppressed', 'blocks')

    def __init__(self, text='', usage=None, ledger=None, suppressed=None,
                 blocks=None):
        self.text = text
        self.usage = usage
        self.ledger = ledger
        #: Everything in this turn that is not prose -- the cards it raised and
        #: the links it earned -- in the shape the message row stores and the
        #: browser re-renders from. Kept apart from ``ledger`` because that is a
        #: record for us and this is a record for them.
        self.blocks = blocks or {}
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

    async def run(self, history, attachments, profile, recent_tools=(),
                  message=None, offered_last=()):
        """Yield ``{'event': ..., 'data': ...}`` and finish with a TurnResult.

        The final item yielded is always ``{'event': 'result', 'data':
        TurnResult}``; the runtime persists from that rather than accumulating
        deltas itself, so the stored message and the streamed one cannot
        disagree.

        ``message`` is the assistant row this turn is filling in. The loop needs
        it only so that a card it raises is attached to the bubble it was raised
        under -- without that link a reopened thread has the right cards in the
        wrong places.

        ``offered_last`` is what the previous assistant turn was offered, which
        is what keeps the answer to its question reaching the same tool. See
        `agent/tools/router.py`.
        """
        ledger = TurnLedger()
        access, access_error = await self._load_access()

        # Accumulated across tool rounds and handed to the runtime at the end,
        # so a reopened thread shows the same cards and links the live one did.
        references, proposals, findings = [], [], []
        ingest_blocks = []

        # Read before the interpreter runs, because it needs them too.
        carried = carried_findings(history)
        cards = proposed_cards(await self._recent_cards())

        capabilities = None
        offered = []
        #: Set only when NEXORA_AI_INTERPRETER != 'off' and access resolved --
        #: read again at the end of the turn to persist WorkState. See there
        #: for why that happens after the loop rather than here.
        spec = None
        decision = None
        interpreter_mode = 'off'
        if access is not None:
            capabilities = resolve(access, budget=self.budget)
            message_text = history[-1].content if history else ''
            # No fallback set. A message that matches no tool gets no tools,
            # and the model is told so -- see `agent/tools/router.py`. Handing
            # a small model a default tool is handing it an instruction to use
            # one, which is how "hello" came to be answered with somebody's
            # leave balance.
            offered = router.select(
                capabilities.allowed, message_text, self.budget,
                recent_names=recent_tools,
                # A file is part of what was asked, not context around it.
                # Only one sent *with this message*: a file from earlier in
                # the thread is context, and must not make every later message
                # look like it carries a document.
                has_attachments=_has_new_file(attachments),
                # "250000000" answers a question; it does not start a subject.
                offered_last=offered_last,
            )

            # Same small-talk short-circuit router.select applies to itself,
            # repeated here rather than reused, because it is a one-line
            # condition and the alternative is router.select returning a
            # flag on every call for the one caller that needs it. A greeting
            # must get no tools at all, meta tool included -- see
            # agent.tools.router's module docstring on why a model handed
            # anything at all calls it.
            is_small_talk = (not _has_new_file(attachments)
                             and router.is_small_talk(message_text))

            interpreter_mode = getattr(settings, 'NEXORA_AI_INTERPRETER', 'off')
            if interpreter_mode != 'off':
                # Shadow: computed and logged to the ledger, never consulted
                # for `offered`, the prompt, or the reply. See
                # nexora_ai/settings/base.py's comment on this setting.
                # What the transcript alone does not show: the question a card
                # is waiting on, what was just looked up, and what the thread
                # is working towards. Without these "casual leave" -- the
                # answer to "which leave type?" -- read as a new request
                # missing its dates, and "BOQH-2609-0001" as one missing its
                # filters.
                spec = await interpret(
                    self.provider, self.budget, message_text, capabilities.allowed,
                    recent_turns=[
                        (m.role, m.content) for m in history[-(_INTERPRETER_CONTEXT_TURNS + 1):-1]
                    ],
                    context_notes=_interpreter_notes(
                        carried, cards, await self._load_work_state(),
                    ),
                )
                decision = policy.decide(spec)
                ledger.interpret({
                    'mode': spec.mode,
                    'actions': list(spec.actions),
                    'capability_hints': list(spec.capability_hints),
                    'ask_field': decision.ask_field,
                    'assumed': list(decision.assumed),
                    'blocked_write': decision.blocked_write,
                    'dropped': list(spec.dropped),
                })

                # An unresolved field no longer empties `offered`. It used to:
                # "nothing else runs until it's answered", enforced by handing
                # the model no tools. But the interpreter's guess that a field
                # is missing was wrong often enough -- "filters", "group_by",
                # a period the tool defaults itself -- that mid-conversation
                # turns were routinely left with nothing to call, and replied
                # "the leave tool isn't available right now" to a person whose
                # previous message had used it. A new chat worked because
                # there was no history for the guess to trip over.
                #
                # The question is still put to the model (see
                # prompts.ask_field_message), as a thing to check rather than
                # a lock. A write that is genuinely missing a detail is asked
                # about by its own card, which is where the question belongs.
                if interpreter_mode == 'on' and not is_small_talk and (
                        spec.mode != 'converse' or spec.actions
                        or decision.ask_field):
                    # Only on a turn that actually asked for something --
                    # `spec.mode not in ('converse',) or spec.actions`. A
                    # `converse` turn with no actions can still carry a
                    # `capability_hints` guess (a continuity read on
                    # "thanks!" -> `leave_balance`), and unioning that in
                    # unconditionally would re-offer a tool on a reply that
                    # isn't asking for anything -- exactly what
                    # router.is_small_talk and find_capability's own gate
                    # below both exist to prevent. See progress.md's
                    # shadow-mode review note for where this design came from.
                    already_offered = {s.name for s in offered}
                    hinted = [
                        capabilities.spec(name) for name in spec.capability_hints
                        if name not in already_offered and capabilities.spec(name)
                    ]
                    if hinted:
                        offered = [*offered, *hinted]

            if (not is_small_talk
                    and getattr(settings, 'NEXORA_AI_FIND_CAPABILITY', 'off') == 'on'
                    and self.budget.tier != Tier.MINIMAL):
                # A meta tool, never a router match (no triggers/phrases) and
                # never in `capabilities.allowed` (see ToolSpec.meta), so it
                # has to be added here explicitly rather than earned by score.
                meta_tool = get_tool('find_capability')
                if meta_tool is not None and meta_tool.name not in {s.name for s in offered}:
                    offered = [*offered, meta_tool]

            if not is_small_talk and (access.locations or access.is_superuser):
                # Their own scope, listed in full -- see
                # `agent/tools/catalog/locations.py`.
                lister = get_tool('list_locations')
                if lister is not None and lister.name not in {s.name for s in offered}:
                    offered = [*offered, lister]

            if attachments and not is_small_talk:
                # The conversation has a file in it, so reading one is always
                # on the table -- see `agent/tools/catalog/documents.py`.
                reader = get_tool('read_attachment')
                if reader is not None and reader.name not in {s.name for s in offered}:
                    offered = [*offered, reader]

            ledger.offer(offered)

        # Only findings set this. A card is what the assistant *offered*, not
        # something it looked up, so it must not license a read claim.
        ledger.carried = carried is not None

        messages = self._build_prompt(
            history, attachments, profile, capabilities, offered, access_error,
            [block for block in (carried, cards) if block is not None],
            decision=decision if interpreter_mode == 'on' else None,
        )

        gate = ClaimGate(ledger, capabilities)
        context = ToolContext(
            user=self.user,
            user_token=self.user_token,
            conversation_id=str(self.conversation.id),
            access=access,
            company_reference_id=getattr(self.user, 'company_reference_id', None),
            capabilities=capabilities,
        )

        usage = None
        definitions = tool_definitions(
            offered, verbose=self.budget.verbose_tool_descriptions
        )

        # Phase 5's completion check: did this turn's own `spec.actions`
        # actually get satisfied, not just attempted. `(call, result)` pairs
        # for every call made so far, cumulative across rounds -- richer than
        # `ledger.entries`, which drops `arguments` and cannot tell a compared
        # call from a plain one. Only meaningful once the interpreter is
        # actually deciding this turn's actions; `spec is None` (interpreter
        # off, or off this tier) means there is nothing to check against.
        turn_calls_and_results = []
        completion_note_added = False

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
                if not (call.get('name') or '').strip():
                    # A backend that accepted a tool definition it did not
                    # understand. The executor handles this correctly on its
                    # own -- an unknown tool is refused, and the honesty gate
                    # then stops the model inventing the answer it could not
                    # look up -- so the turn stays truthful and *nothing fails*.
                    # That is exactly why it needs saying out loud: the symptom
                    # is a well-behaved assistant that has quietly lost every
                    # ability it has, and there is no other line in any log
                    # that distinguishes it from a model too small to call a
                    # tool at all.
                    logger.warning(
                        "Nameless tool call in %s from %s/%s -- tools are "
                        "probably being sent in a shape this backend does not "
                        "understand; see agent.providers.base.normalise_tools.",
                        self.conversation.id, self.provider.name,
                        self.provider.model,
                    )
                called_spec = get_tool(call.get('name') or '')
                if (interpreter_mode == 'on' and decision is not None
                        and decision.blocked_write
                        and called_spec is not None and called_spec.mutating):
                    # `must_resolve_before_write`, upheld: a write is never
                    # previewed or confirmed while the turn still owes an
                    # answer to a question about it. This is the backstop for
                    # exactly the case `ambiguous_cancellation_with_no_id`
                    # names -- a model that goes ahead and calls the tool
                    # anyway, guessing at the missing field, rather than
                    # asking first. Refused here, before the executor's own
                    # checks run, so nothing this specific to that field is
                    # even attempted.
                    result = refused(
                        "Part of this request is still unresolved and it "
                        "would change something. Do not call this tool yet "
                        "-- ask the user the missing question first.",
                        service=called_spec.service, mutating=True,
                    )
                else:
                    result = await sync_to_async(execute)(
                        call, capabilities, context, self.budget
                    )
                ledger.record(call.get('name') or '?', result)
                turn_calls_and_results.append((call, result))
                if result.evidence and message is not None:
                    # A row needs a message to be attached to. `message` is
                    # only absent when a caller drives the loop without one
                    # (today, only tests) -- production always supplies the
                    # row `_create_assistant_message` made before this turn
                    # started. There is nowhere else this evidence could live,
                    # so it is dropped rather than written orphaned.
                    ledger.evidence_ids.extend(
                        await self._store_evidence(result.evidence, message)
                    )

                if call.get('name') == 'find_capability' and result.status == Status.OK:
                    # A match becomes callable for the rest of this turn --
                    # rebuilding `definitions` is what makes the *next*
                    # round's `step_tools` include it. Always a subset of
                    # `capabilities.allowed`: `find_capability`'s own search
                    # (agent/tools/catalog/discovery.py) only ever matches
                    # against what this caller may use, so nothing is added
                    # here that the executor would refuse anyway.
                    matched_names = (result.data or {}).get('tool_matches') or ()
                    already_offered = {s.name for s in offered}
                    newly_offered = [
                        capabilities.spec(name) for name in matched_names
                        if name not in already_offered and capabilities.spec(name)
                    ]
                    if newly_offered:
                        offered = [*offered, *newly_offered]
                        definitions = tool_definitions(
                            offered, verbose=self.budget.verbose_tool_descriptions
                        )

                # One condition, used twice on purpose: the model is told the
                # rows are on screen exactly when they actually are.
                panelled = bool(
                    result.status in Status.EVIDENCE and result.text
                )
                # One answer, not two. A result's own text used to be shown in
                # a block under the reply as well as retold in it, and people
                # read the same thing twice. Now the reply is the answer; a
                # result that is a list adds its rows as a table, and nothing
                # else is shown beside it.
                #
                # The text block survives only below the advanced tier, where
                # it was put for a reason: a small model relays a four-row
                # balance faithfully about half the time.
                tabled = bool(panelled and isinstance(result.display, dict)
                              and result.display.get('rows'))
                shown = tabled or self.budget.tier != Tier.ADVANCED
                messages.append(
                    prompts.tool_result_message(
                        call.get('name') or 'tool', result, self.budget,
                        panelled=panelled, tabled=tabled, shown=shown,
                        # The same fallback `_assistant_tool_turn` uses, so the
                        # result and the call it answers agree on the id.
                        call_id=call.get('id') or call.get('name'),
                    )
                )
                yield {'event': 'tool', 'data': {
                    'name': call.get('name'),
                    'status': result.status,
                    'scope': result.scope_note,
                }}

                # A tool that started a long job says so by putting an id
                # in its data. Streamed as its own event rather than folded
                # into `findings`, because it is not a finding -- nothing has
                # been found yet -- and because the panel has to mount a
                # component that polls, which a text block cannot do.
                ingest = ingest_block(result)
                if ingest:
                    ingest_blocks.append(ingest)

                if result.references:
                    references.extend(result.references)

                if panelled:
                    # Stored so a follow-up can be answered from it rather than
                    # from a second guess at which tool to call. The tool's own
                    # formatted text, not the model's retelling of it: the
                    # retelling is what dropped "(3 awaiting approval)" and left
                    # the next question unanswerable.
                    findings.append({
                        'tool': call.get('name') or 'tool',
                        # `for_user`, never `text`: the panel is read by a
                        # person, and a handler's instructions to the model
                        # belong to the other audience. See ToolResult.note.
                        'text': result.for_user,
                        # The same answer laid out as a title, figures and a
                        # table, for the tools that provide one. The panel
                        # falls back to `text` when this is absent.
                        **({'display': result.display} if tabled else {}),
                        # Whether the browser shows this at all. Stored either
                        # way: a follow-up is answered from it.
                        'show': shown,
                    })

                if result.status == Status.PROPOSED and result.interaction:
                    # Stored now, streamed later. Writing the row here is what
                    # lets a failure downgrade the turn to prose -- showing a
                    # button that will 404 is worse than showing none -- but
                    # the card itself is held until the text is out. See the
                    # block below the loop for why.
                    stored = await self._store_interaction(result.interaction, message)
                    if stored is None:
                        continue
                    proposals.append(stored)

            if (interpreter_mode == 'on' and spec is not None and spec.actions
                    and not completion_note_added):
                # Checked after every round, not just once, because a
                # comparison satisfied in round two must not still read as
                # missing -- but the note itself is added at most once: a
                # model told the same thing three times is not more likely to
                # act on it the fourth. Left in place for the final, toolless
                # pass too (see completion.py's docstring): even there, it is
                # what turns a confidently wrong "done" into an honestly
                # incomplete answer.
                still_missing = completion.missing(spec, turn_calls_and_results)
                if still_missing:
                    messages.append(prompts.completion_note_message(still_missing))
                    completion_note_added = True

        if interpreter_mode == 'on' and spec is not None and spec.actions:
            # The turn's final word on completeness, for measurement --
            # separate from the mid-turn note above, which only ever fires
            # once and may be stale by the time the turn actually ends.
            ledger.complete(completion.missing(spec, turn_calls_and_results))

        for piece in gate.finish():
            yield {'event': 'delta', 'data': {'text': piece}}

        if getattr(settings, 'NEXORA_AI_FIGURE_GATE', 'off') != 'off':
            # After gate.finish(), never before -- gate.emitted is only
            # complete once any tail text and correction have been flushed
            # into it. Shadow only: this logs and never changes `gate.emitted`
            # or anything that was already streamed to the user.
            user_text = history[-1].content if history else ''
            # "19 locations including ..." is real and correct, and reaches
            # the model two different ways neither of which is a tool's own
            # data: `capabilities.location_note` (agent/capabilities.py),
            # rendered into the system prompt by `prompts.scope_message`, and
            # `ToolResult.scope_note`, a per-call note the executor's own
            # scoping (`agent.tools.executor._apply_scope`) sets when it
            # narrows a Scope.LOCATION call. Missing both is how this turn's
            # first two real live checks each caught their own false
            # positive -- the count is Python-computed and true, just never
            # printed by a tool the way `for_user` text is.
            location_note = (
                capabilities.location_note(getattr(self.user, 'company_reference_id', None))
                if capabilities is not None else ''
            )
            known_values = collect_known_values(
                texts=[
                    user_text, location_note,
                    *(result.for_user for _, result in turn_calls_and_results if result.for_user),
                    *(result.scope_note for _, result in turn_calls_and_results if result.scope_note),
                ],
                evidence=[
                    record for _, result in turn_calls_and_results
                    for record in result.evidence
                ],
            )
            unsupported = FigureCheck(known_values).unsupported(gate.emitted)
            ledger.figures = {'unsupported': list(unsupported)}
            if unsupported:
                logger.info(
                    "FigureCheck (shadow): unsupported figures %s in %s",
                    unsupported, self.conversation.id,
                )

        if capabilities is not None:
            logger.info(
                "Turn in %s: tier=%s offered=%s used=%s violations=%s",
                self.conversation.id, self.budget.tier,
                [s.name for s in offered], ledger.tools_used,
                len(ledger.violations),
            )

        # After the text, never before. A link rail that appears while the
        # sentence explaining it is still arriving reads as the reply having
        # finished early.
        # The findings first: they are the answer, and the links are what to do
        # about it. Both after the text, so neither arrives while the sentence
        # explaining it is still being written.
        if findings:
            yield {'event': 'findings', 'data': {'items': findings}}

        # After the findings, before the cards: it is the answer arriving, and
        # whatever card follows is what to do about it.
        for block in ingest_blocks:
            yield {'event': 'boq_ingest', 'data': block}

        # The card belongs to the same beat as the sentence that introduces it.
        # Emitted from inside the tool loop it arrived *first*, several seconds
        # ahead of the narration, so the panel put a question with buttons on
        # screen and only then began explaining what it was -- and the first
        # thing the reader did was answer a question they had not read yet.
        for proposal in proposals:
            yield {'event': 'interaction', 'data': proposal}

        deduped = _unique_references(references)
        if deduped:
            yield {'event': 'references', 'data': {'items': deduped}}

        # The turn's own numbers, read back out of evidence rather than out of
        # the model's retelling -- see agent.evidence.facts's docstring for
        # why this is deliberately generic across every dataset. 'off' by
        # default: see NEXORA_AI_FACTS_BLOCK in nexora_ai/settings/base.py.
        facts = []
        assumed = []
        if getattr(settings, 'NEXORA_AI_FACTS_BLOCK', 'off') != 'off':
            facts = build_facts([
                record for _, result in turn_calls_and_results
                for record in result.evidence
            ])
            if decision is not None and decision.assumed:
                assumed = list(decision.assumed)
            if facts:
                yield {'event': 'facts', 'data': {'items': facts}}
            if assumed:
                yield {'event': 'assumed', 'data': {'fields': assumed}}

        # References only. A card's *current* state -- still open, answered,
        # expired -- lives on the PendingInteraction row and is serialised from
        # there, because a copy frozen into the message at streaming time would
        # show an answered card as still awaiting an answer every time the
        # thread was reopened.
        blocks = {}
        if deduped:
            blocks['references'] = deduped
        if findings:
            blocks['findings'] = findings
        if ingest_blocks:
            # Stored, not only streamed. A document read takes minutes and
            # outlives the connection that started it -- closing the panel,
            # reloading, or coming back after lunch must still show the
            # progress and then the review table. Streaming it alone meant the
            # panel emptied on the first reload and the work looked lost.
            #
            # One per bubble: the block is a pointer to an extraction row, and
            # everything about it is polled from the server, so the last one
            # is as good as the first and a list would only be ambiguous.
            blocks['boq_ingest'] = ingest_blocks[-1]
        if facts:
            blocks['facts'] = facts
        if assumed:
            blocks['assumed'] = assumed

        if spec is not None:
            # After the tool loop, not before it: `ledger` only has this
            # turn's completed steps once the loop above has run, and
            # `agent.work.state.merge` reads them. Persisting in shadow mode
            # too is deliberate -- it costs one row per turn and means the
            # state a real 'on' turn would have inherited is not a blank
            # slate the day the flag flips.
            previous = await self._load_work_state()
            await self._save_work_state(merge_work_state(previous, spec, decision, ledger))

        yield {'event': 'result', 'data': TurnResult(
            text=gate.emitted,
            usage=usage,
            ledger=ledger,
            suppressed=gate.violation,
            blocks=blocks,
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

    @sync_to_async
    def _recent_cards(self):
        """The last few cards this conversation raised, newest last.

        Read live rather than frozen into the message, so a card the user has
        since declined is described as declined. The assistant nagging about
        something already refused is the same failure as it forgetting what it
        proposed, one turn later.
        """
        from conversations.models import PendingInteraction

        rows = list(
            PendingInteraction.objects
            .filter(conversation=self.conversation)
            .order_by('-created_at')[:settings.NEXORA_AI_CARRIED_CARD_COUNT]
        )
        described = []
        for row in reversed(rows):
            payload = row.payload if isinstance(row.payload, dict) else {}
            described.append({
                'title': payload.get('title'),
                'facts': payload.get('facts') or [],
                'state': row.get_status_display().lower(),
            })
        return described

    @sync_to_async
    def _load_work_state(self):
        """This conversation's carried state, or an empty one on its first turn."""
        from conversations.models import WorkState

        row = WorkState.objects.filter(conversation=self.conversation).first()
        return row.state if row else empty_work_state()

    @sync_to_async
    def _save_work_state(self, state):
        from conversations.models import WorkState

        WorkState.objects.update_or_create(
            conversation=self.conversation, defaults={'state': state},
        )

    def _build_prompt(self, history, attachments, profile, capabilities,
                      offered, access_error, carried=None, decision=None):
        messages = build_messages(
            history, attachments,
            conversation=self.conversation,
            user=self.user,
            profile=profile,
            system=prompts.system_message(self.budget),
            findings=carried,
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
        companies = prompts.companies_message(
            capabilities.access, getattr(self.user, 'company_reference_id', None)
        )
        if companies:
            blocks.append(companies)

        if decision is not None and decision.ask_field:
            # Takes precedence over disclosing an assumption: `policy.decide`
            # only ever produces both together when they concern different
            # fields, and the turn is stopping to ask regardless, so there is
            # nothing yet to have used an assumed value *for*.
            blocks.append(prompts.ask_field_message(decision.ask_field))
        elif decision is not None and decision.assumed:
            blocks.append(prompts.assumed_fields_message(decision.assumed))

        for offset, block in enumerate(blocks):
            messages.insert(insert_at + offset, block)

        return messages

    @sync_to_async
    def _store_evidence(self, records, message):
        """Persist this call's :class:`~agent.evidence.record.EvidenceRecord`
        rows as :class:`conversations.models.Evidence`, tied to the message
        that is filling in.

        Returns the ids written, as strings, so the caller can fold them into
        :meth:`agent.work.state.merge`'s ``evidence_ids`` without a second
        query for what was just created.
        """
        from conversations.models import Evidence

        ids = []
        for record in records:
            row = Evidence.objects.create(
                conversation=self.conversation,
                message=message,
                service=record.service,
                provider=record.provider,
                tool_name=record.tool_name,
                params=record.params,
                scope=record.scope,
                period_start=record.period_start,
                period_end=record.period_end,
                computed_at=record.computed_at,
                ttl_seconds=record.ttl_seconds,
                metric_version=record.metric_version,
                values=record.values,
                coverage=record.coverage,
                derived_from=list(record.derived_from),
            )
            ids.append(str(row.id))
        return ids

    @sync_to_async
    def _store_interaction(self, interaction, message=None):
        """Persist a card and settle whatever it replaces.

        Returns the payload to stream, or ``None`` when the row could not be
        written -- the caller then says nothing about it, because a card the
        server cannot resolve is worse than no card.

        Superseding is not tidiness. Two live cards for the same tool in one
        thread make "yes" ambiguous, and the whole point of a card is that the
        answer cannot be ambiguous.
        """
        from django.utils import timezone
        from conversations.models import PendingInteraction

        try:
            PendingInteraction.objects.filter(
                conversation=self.conversation,
                tool_name=interaction.tool_name,
                status=PendingInteraction.Status.PENDING,
            ).update(
                status=PendingInteraction.Status.SUPERSEDED,
                answered_at=timezone.now(),
            )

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
            logger.exception("Could not store interaction for %s", self.conversation.id)
            return None

        payload = row.payload
        payload['expires_at'] = row.expires_at.isoformat()
        return payload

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


def ingest_block(result):
    """The document-reading panel a tool asked for, or ``None``.

    Public because `agent.runtime` needs it too: the BOQ reader runs only from
    a confirmed card, so its result arrives down `stream_outcome` rather than
    through this loop, and both paths have to put the same block on the bubble.

    Recognised by the shape of the result rather than by tool name, so a second
    tool that reads a document needs no change here. Only an ``OK`` result
    counts: a tool that failed to start a job must not put a progress bar on
    screen that will never move.
    """
    if result.status != Status.OK or not isinstance(result.data, dict):
        return None
    extraction_id = result.data.get('extraction_id')
    if not extraction_id:
        return None
    block = {'extraction_id': str(extraction_id)}
    # `boq_header_code` used to be seeded here for the review screen's picker.
    # The picker no longer asks for a BOQ -- it asks for the *work*, and
    # creates the BOQ -- so there is nothing for the model to seed, which is
    # the better answer anyway: by the time somebody looks at the table the
    # turn that read the document is minutes old.
    if result.data.get('company_id'):
        block['company_id'] = str(result.data['company_id'])
    return block


def _unique_references(references):
    """First occurrence of each href wins, order preserved.

    Two tools in one turn often point at the same screen -- a balance lookup and
    a leave listing both lead to My Leave Requests -- and a rail with the same
    chip twice looks like a bug in a way that says nothing good about the
    figures above it.
    """
    seen, unique = set(), []
    for reference in references:
        href = (reference or {}).get('href')
        if not href or href in seen:
            continue
        seen.add(href)
        unique.append(dict(reference))
    return unique
