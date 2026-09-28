"""What the interpreter decided the user wants, in a shape Python trusts.

The interpreter (:mod:`agent.intent.interpreter`, standard and advanced tiers
only) asks a model for JSON describing one turn. A model's JSON is not data
until something has checked it -- a hosted model can drop a field, invent an
enum value that reads plausibly, or nest something the wrong way, and none of
that should ever reach :mod:`agent.tools.router` or the executor's scope
checks as if it were trusted input.

:func:`RequestSpec.from_dict` is that boundary. It never raises on bad input:
an unknown key is dropped, an enum value outside its set is dropped (falling
back to the field's safe default), and a malformed entry inside a list is
skipped rather than failing the whole turn. The cost of being wrong here is
one field silently reverting to "unknown" or "converse" -- the safest
reading, never a crash and never a value invented to fill the gap. A caller
that wants to know whether the interpretation was clean reads ``dropped``.
"""
from dataclasses import dataclass, field

#: What kind of turn this is. ``converse`` is the safe default: it asks
#: nothing of the router and offers no tools, which is the right fallback
#: for a mode a model invents or omits.
MODES = frozenset({
    'converse', 'explain', 'retrieve', 'investigate', 'produce', 'change',
    'coordinate',
})

ACTIONS = frozenset({
    'query', 'compare', 'rank', 'explain', 'report', 'deliver', 'create',
    'update',
})

CONSEQUENCES = frozenset({'context', 'assume', 'ask', 'must_resolve_before_write'})

_PERIOD_KEYS = frozenset({'kind', 'from', 'to', 'compare_to'})


def _clean_strings(value):
    """A tuple of the strings in ``value``, everything else dropped."""
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(item for item in value if isinstance(item, str) and item)


def _clean_entities(value):
    if not isinstance(value, (list, tuple)):
        return ()
    entities = []
    for item in value:
        if not isinstance(item, dict):
            continue
        text = item.get('text')
        if not isinstance(text, str) or not text:
            continue
        kind = item.get('kind')
        entities.append({
            'kind': kind if isinstance(kind, str) else '',
            'text': text,
        })
    return tuple(entities)


def _clean_period(value):
    if not isinstance(value, dict):
        return {}
    return {
        key: val for key, val in value.items()
        if key in _PERIOD_KEYS and isinstance(val, str) and val
    }


def _clean_unresolved(value):
    if not isinstance(value, (list, tuple)):
        return ()
    unresolved = []
    for item in value:
        if not isinstance(item, dict):
            continue
        field_name = item.get('field')
        consequence = item.get('consequence')
        if not isinstance(field_name, str) or not field_name:
            continue
        if consequence not in CONSEQUENCES:
            continue
        unresolved.append({'field': field_name, 'consequence': consequence})
    return tuple(unresolved)


def _clean_filters(value):
    """Filters are opaque key/value pairs the model may name freely.

    Kept as plain strings on both sides -- the executor's own scope handling
    (``RESERVED_ARGUMENTS``, ``Scope.LOCATION``) is what turns a location
    *name* into an authorised location, and this layer is not where that
    happens. See the module docstring: this is about shape, not policy.
    """
    if not isinstance(value, dict):
        return {}
    return {
        str(key): str(val) for key, val in value.items()
        if isinstance(key, str) and isinstance(val, (str, int, float))
    }


@dataclass(frozen=True)
class RequestSpec:
    """One turn's interpretation. See the module docstring for the contract."""

    outcome: str = ''
    mode: str = 'converse'
    actions: tuple = field(default_factory=tuple)
    subject: str = ''
    entities: tuple = field(default_factory=tuple)
    period: dict = field(default_factory=dict)
    group_by: tuple = field(default_factory=tuple)
    filters: dict = field(default_factory=dict)
    stated: tuple = field(default_factory=tuple)
    inferred: tuple = field(default_factory=tuple)
    unresolved: tuple = field(default_factory=tuple)
    continues_work: bool = False
    capability_hints: tuple = field(default_factory=tuple)
    #: Field names the model sent that were rejected or coerced to a default,
    #: for whoever is watching the interpreter's accuracy. Never read by
    #: anything that decides what to offer or say -- see the module docstring.
    dropped: tuple = field(default_factory=tuple)

    @classmethod
    def from_dict(cls, data):
        """Build a spec from the interpreter's JSON. Never raises.

        ``data`` that is not even a dict (a parse failure, a bare string)
        yields the all-defaults spec -- ``mode='converse'``, nothing offered,
        nothing assumed. That is the same outcome as the interpreter call
        failing outright, which is deliberate: a spec nobody can trust should
        behave exactly like no spec at all.
        """
        if not isinstance(data, dict):
            return cls(dropped=('<not a dict>',))

        dropped = []

        mode = data.get('mode')
        if mode not in MODES:
            if 'mode' in data:
                dropped.append('mode')
            mode = 'converse'

        actions = tuple(a for a in _clean_strings(data.get('actions')) if a in ACTIONS)
        if 'actions' in data and len(actions) != len(data.get('actions') or ()):
            dropped.append('actions')

        outcome = data.get('outcome')
        outcome = outcome if isinstance(outcome, str) else ''

        subject = data.get('subject')
        subject = subject if isinstance(subject, str) else ''

        continues_work = bool(data.get('continues_work', False))

        return cls(
            outcome=outcome,
            mode=mode,
            actions=actions,
            subject=subject,
            entities=_clean_entities(data.get('entities')),
            period=_clean_period(data.get('period')),
            group_by=_clean_strings(data.get('group_by')),
            filters=_clean_filters(data.get('filters')),
            stated=_clean_strings(data.get('stated')),
            inferred=_clean_strings(data.get('inferred')),
            unresolved=_clean_unresolved(data.get('unresolved')),
            continues_work=continues_work,
            capability_hints=_clean_strings(data.get('capability_hints')),
            dropped=tuple(dropped),
        )

    @property
    def mutating(self):
        """Does fulfilling this outcome change something?"""
        return self.mode in ('change', 'coordinate') or bool(
            set(self.actions) & {'create', 'update', 'deliver'}
        )
