"""Did this turn actually produce what its own actions promised?

:class:`~agent.intent.spec.RequestSpec` names what a turn is *for*
(``actions``, e.g. ``('query', 'compare')``), not what happened. A model that
says "compare" and then calls a plain, uncompared lookup has not finished the
turn, whatever its reply goes on to claim -- and nothing before this module
checked for the gap, because :mod:`agent.grounding` only ever asks "is this
sentence supported by *something* that ran", not "did the thing that ran
match what this turn was for".

Two of the six actions the architecture doc names are checkable today,
because each has exactly one real producer:

* ``compare`` -- satisfied only when some call this turn was actually asked
  to compare (``arguments['compare']`` set) and came back as evidence. Only
  ``query_dataset`` implements this today.
* ``rank`` -- satisfied only when some call was asked to group
  (``arguments['group_by']`` set) and came back as evidence -- this
  project's one existing form of ranking (``compute.rank_declines``, "worst
  decline first") is always a breakdown by group, never a separate action.

``report`` and ``deliver`` are specified the same concrete way (an export
reference reached the user; a write actually completed) but are **not**
checked here, and this was a live, caught mistake corrected in the same
round it shipped, not a design left for later: the first real turn to
exercise this module was tagged by the interpreter with ``actions=['query',
'compare', 'report']`` for an ordinary "how does this month compare to last
month" question -- nobody asked for an export, but the interpreter's own
tagging is not precise enough yet to tell "report" the action apart from
"report" the loose English sense of "tell me about it". Because no
``export_report`` exists at all (Phase 7), checking it would then *always*
fail, on every turn the interpreter tags this way, and the loop dutifully
told the model "still missing: an exported report", which the model
dutifully repeated to the user as the comparison being "incomplete" --
correct about what does not exist, actively misleading about what the user
actually asked for. Checking an action nothing can ever satisfy is not a
safe default the way ``query``/``explain`` being uncheckable is: those two
are simply always satisfied, this pair would be always *dissatisfied*, and
"tell the model something is permanently broken" is a worse failure mode
than "check nothing" when the tagging that triggers it is unreliable.
Re-enable each once its producer exists (Phase 6 for ``deliver``, Phase 7 for
``report``) -- at that point a "missing" verdict means what it says, rather
than nothing.

``create`` and ``update`` are two more of the six with no producer-shaped
artifact to check (a write's own status already speaks for itself, via
``ClaimGate.performed_write``), so they join ``query``/``explain`` as never
reported missing here.
"""

#: One line per action naming the thing this module looks for, read by
#: :func:`note_for` and nowhere else -- the wording is for the model
#: (:mod:`agent.prompts` builds the system message from it), never the user.
#: Only ``compare``/``rank`` appear -- see the module docstring for why
#: ``report``/``deliver`` are deliberately absent from both this and
#: ``_CHECKS`` below, not merely unlisted by omission.
_LABELS = {
    'compare': 'a comparison with another period or group',
    'rank': 'a ranking by group',
}


def _compare_satisfied(calls_and_results):
    return any(
        (call.get('arguments') or {}).get('compare') and result.is_evidence
        for call, result in calls_and_results
    )


def _rank_satisfied(calls_and_results):
    return any(
        (call.get('arguments') or {}).get('group_by') and result.is_evidence
        for call, result in calls_and_results
    )


#: Only actions with a real, checkable artifact -- and a producer able to
#: satisfy it -- appear here. ``report``/``deliver`` are deliberately absent;
#: see the module docstring for the live-caught reason. An action absent from
#: this dict is never reported missing.
_CHECKS = {
    'compare': _compare_satisfied,
    'rank': _rank_satisfied,
}


def missing(spec, calls_and_results):
    """The subset of ``spec.actions`` this turn has not yet satisfied.

    ``calls_and_results`` is ``[(call, ToolResult), ...]`` for every call made
    so far this turn, in the shape :mod:`agent.loop` already holds them in --
    not the ledger's own log, which drops ``arguments`` and is not enough to
    tell a compared call from a plain one. Cumulative across rounds on
    purpose: a turn that queries in round one and compares in round two has
    still satisfied ``compare`` by the time round two's results are in.

    Order-preserving and a plain tuple, so a caller may join it straight into
    a sentence without re-sorting or re-deduplicating -- ``spec.actions``
    itself is already the model's own ordering.
    """
    return tuple(
        action for action in spec.actions
        if action in _CHECKS and not _CHECKS[action](calls_and_results)
    )


def note_for(missing_actions):
    """One system sentence naming what is still missing, or ``''`` for none.

    Read by the model, on the next round's prompt -- never rendered to the
    user directly, the same separation :mod:`agent.tools.results` draws
    between ``ToolResult.text`` and ``ToolResult.note``.
    """
    if not missing_actions:
        return ''
    named = ', '.join(_LABELS.get(action, action) for action in missing_actions)
    return (
        f"Still missing: {named}. If a tool can provide it, call one before "
        f"answering. If none can, say plainly in your reply that this part "
        f"is incomplete and why -- do not present the answer as whole."
    )
