"""One structured call that says what a turn is actually asking for.

Standard and advanced tiers only -- a small local model cannot reliably
produce JSON that matches a schema, and asking it to try spends a whole
extra round trip to fail. Those tiers keep the lexical router
(:mod:`agent.tools.router`) as their only path, same as today.

This module never raises past :func:`interpret`. A model backend that errors,
times out, or answers with something that is not the JSON asked for all
produce the same thing: the default :class:`~agent.intent.spec.RequestSpec`
-- ``mode='converse'``, nothing offered, nothing assumed. That is
deliberate and it mirrors :meth:`RequestSpec.from_dict`'s own contract for a
non-dict payload (see that module): a spec nobody can trust must behave
exactly like no spec at all, never like a best-effort guess dressed up as
one. The caller (eventually :mod:`agent.loop`) falls back to the router
exactly as it does today when this returns the default spec.
"""
import logging

from ..budget import Tier
from ..ingestion.extractor import PageUnreadable, parse_reply
from ..providers import ChatMessage, ProviderError
from .spec import RequestSpec

logger = logging.getLogger('nexora_ai.agent')

#: Kept in one place so the schema the model is told about and the fields
#: :class:`~agent.intent.spec.RequestSpec` actually accepts cannot drift
#: apart from having been typed twice.
_SCHEMA_HINT = """Reply with one JSON object and nothing else -- no prose, \
no markdown fence. Fields:
{
  "outcome": "one sentence: what the person wants to be true when this turn ends",
  "mode": one of "converse" | "explain" | "retrieve" | "investigate" | "produce" | "change" | "coordinate",
  "actions": a list from "query" | "compare" | "rank" | "explain" | "report" | "deliver" | "create" | "update",
  "subject": "what this is about, a few words",
  "entities": [{"kind": "person|location|department|project|...", "text": "the name as written"}],
  "period": {"kind": "today|yesterday|this_week|last_week|this_month|last_month|this_quarter|last_quarter|q1|q2|q3|q4|this_year|last_year", "compare_to": "previous_period|same_period_last_year (omit if no comparison was asked for)"},
  "group_by": ["a dimension the answer should be broken down by, if any"],
  "filters": {"free-form key": "value, e.g. location or department names as the person wrote them"},
  "stated": ["field names above that the person's words actually gave you"],
  "inferred": ["field names above you filled in yourself"],
  "unresolved": [{"field": "name", "consequence": "context|assume|ask|must_resolve_before_write"}],
  "continues_work": true or false -- does this turn continue what the last one was about,
  "capability_hints": ["names from the list below that sound relevant -- [] if none do"]
}

Only list a field as "unresolved" with "ask" when the request truly cannot \
start without it. A tool that takes optional filters, a grouping, or a \
period it can default does not need them asked for -- leave those out.

Never invent a date. Name a period by its "kind" above and nothing computes \
the actual dates but Python. Never invent an id for a person, project, or \
record -- put the name in "entities" and let the tool resolve it."""


def _capability_block(allowed_specs):
    lines = [f'- {spec.name}: {spec.summary or spec.description}' for spec in allowed_specs]
    return 'This person may currently use:\n' + '\n'.join(lines) if lines else \
        'This person currently has no tools available.'


def build_messages(message_text, allowed_specs, recent_turns=(), context_notes=()):
    """The prompt for the interpreter call. Pure, and unit-testable without a
    model: everything a test wants to assert about *what is asked* lives
    here, and everything about *what came back* lives in :func:`interpret`.

    ``recent_turns`` is a short list of ``(role, text)`` pairs, oldest first
    -- enough for "continues_work" and an elliptical follow-up to be judged
    against, not the whole conversation.
    """
    system = (
        'You read one message from a person using an HR/ERP assistant and '
        'describe what they are asking for, as JSON. You do not answer the '
        'question and you do not decide whether it is allowed -- another '
        'part of the system does both.\n\n' + _SCHEMA_HINT
    )
    context_lines = [f'{role}: {text}' for role, text in recent_turns]
    context_block = ('Recent turns:\n' + '\n'.join(context_lines) + '\n\n') if context_lines else ''
    notes = [note for note in context_notes if note]
    if notes:
        # What the turns above do not show: cards on screen, data already
        # fetched, the question still open. A short message is usually the
        # answer to that question, and must not be read as a fresh request
        # with everything missing.
        context_block += (
            'What else is already known in this conversation. If the message '
            'answers a question that is open here, set "continues_work" true '
            'and do NOT list as "unresolved" anything this context or the '
            'earlier turns already supply:\n' + '\n\n'.join(notes) + '\n\n'
        )

    user = f'{_capability_block(allowed_specs)}\n\n{context_block}Message: {message_text}'
    return [ChatMessage(role='system', content=system), ChatMessage(role='user', content=user)]


async def interpret(provider, budget, message_text, allowed_specs, recent_turns=(),
                    context_notes=()):
    """The :class:`~agent.intent.spec.RequestSpec` for one message.

    Returns the safe default spec -- never raises -- when: the tier does not
    support interpretation, the backend errors, or the reply cannot be read
    as the JSON it was asked for. Every one of those is logged, because a
    silent fallback is indistinguishable from "the interpreter agreed there
    was nothing to interpret", and those are very different things to know
    about a deployed model.
    """
    if budget.tier == Tier.MINIMAL:
        return RequestSpec()

    messages = build_messages(message_text, allowed_specs, recent_turns, context_notes)
    try:
        result = await provider.complete(messages)
    except ProviderError as exc:
        logger.warning('Interpreter call failed, falling back to the router: %s', exc.message)
        return RequestSpec()
    except Exception:
        logger.exception('Interpreter call raised unexpectedly, falling back to the router')
        return RequestSpec()

    try:
        parsed = parse_reply(result.text)
    except PageUnreadable as exc:
        logger.warning('Interpreter reply was not readable JSON, falling back to the router: %s', exc)
        return RequestSpec()

    spec = RequestSpec.from_dict(parsed)
    if spec.dropped:
        logger.info('Interpreter reply had fields dropped: %s', spec.dropped)
    return spec
