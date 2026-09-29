"""What a conversation is working on, carried from one turn to the next.

A :class:`~agent.intent.spec.RequestSpec` describes one message in isolation.
"Only Dhaka" is a complete spec on its own -- ``mode='retrieve'``, a
``location`` filter, nothing else -- and says nothing about *what* it is
narrowing. :func:`merge` is where the previous turn's state and this turn's
spec become one answer to "what does the person want right now", the same
way a person reading the thread would.

The whole module is one pure function plus the shape it produces. No I/O, no
Django import, no model here -- :mod:`conversations.models.WorkState` holds
the JSON this returns, and the caller (eventually :mod:`agent.loop`) is the
only thing that loads or saves it. Keeping the function pure is what makes
"only Dhaka updates the location filter and nothing else guesses" a thing a
test can assert directly, without a database in the loop.
"""

#: The shape every state dict has, so a caller reading ``state['filters']``
#: on a conversation's first turn gets ``{}``, never a ``KeyError``.
_EMPTY = {
    'outcome': '',
    'entities': [],
    'filters': {},
    'pending_question': None,
    'completed_steps': [],
    'evidence_ids': [],
}


def empty():
    """A fresh, empty state -- what a conversation starts with."""
    return {**_EMPTY, 'filters': {}, 'entities': [], 'completed_steps': [], 'evidence_ids': []}


def _merge_entities(existing, new):
    """New entities win on a name clash; everything else from both sides stays.

    Matched on ``text`` rather than ``kind`` -- the interpreter is free to
    call the same name a different kind turn to turn (a project once, a
    department the next, both wrong in different ways), and what matters for
    carrying a filter forward is the name the person said, not the label put
    on it.
    """
    merged = {entity['text']: entity for entity in existing}
    for entity in new:
        merged[entity['text']] = entity
    return list(merged.values())


def _completed_tool_names(ledger):
    if ledger is None:
        return []
    return [
        entry.get('tool') for entry in getattr(ledger, 'entries', ())
        if entry.get('status') in ('ok', 'empty') and entry.get('tool')
    ]


def _new_evidence_ids(ledger):
    if ledger is None:
        return []
    return list(getattr(ledger, 'evidence_ids', ()))


def merge(state, spec, decision=None, ledger=None):
    """The next state, given the last one and this turn's interpretation.

    ``continues_work=False`` starts over: a new subject has nothing to do
    with the filters and entities of the last one, and carrying them forward
    would be the same mistake ``agent.tools.router`` documents for its own
    continuity bonus -- a new topic wrongly inheriting an old one's context.

    ``continues_work=True`` applies a *delta* on top of ``state``: a filter
    or an outcome this turn actually named overrides what was there, and
    anything it did not mention stays. ``completed_steps`` only ever grows
    within a continued thread of work -- once ``continues_work`` breaks the
    chain, they reset with everything else. ``evidence_ids`` follows the same
    rule, except that *this* turn's new ids (``ledger.evidence_ids``, filled
    in after :mod:`agent.evidence`'s rows are written) are always appended,
    whether or not the thread continues -- a lookup this turn just made is
    never something to discard, even at the start of a new subject.

    ``pending_question`` always reflects only *this* turn's ``decision`` --
    the previous question, answered or not, does not survive an interpreted
    turn. If it is still unanswered, the interpreter's own ``unresolved``
    list is expected to have said so again, which is how it reappears as
    this turn's ``decision.ask_field`` rather than as a leftover.
    """
    base = state if spec.continues_work else empty()

    filters = {**base.get('filters', {}), **spec.filters} if spec.continues_work else dict(spec.filters)
    entities = (
        _merge_entities(base.get('entities', []), list(spec.entities))
        if spec.continues_work else list(spec.entities)
    )
    completed_steps = [
        *(base.get('completed_steps', []) if spec.continues_work else []),
        *_completed_tool_names(ledger),
    ]
    evidence_ids = [
        *(base.get('evidence_ids', []) if spec.continues_work else []),
        *_new_evidence_ids(ledger),
    ]

    return {
        'outcome': spec.outcome or base.get('outcome', ''),
        'entities': entities,
        'filters': filters,
        'pending_question': decision.ask_field if decision else None,
        'completed_steps': completed_steps,
        'evidence_ids': evidence_ids,
    }
