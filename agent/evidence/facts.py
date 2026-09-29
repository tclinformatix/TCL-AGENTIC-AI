"""The ``facts`` block: scalar figures this turn's evidence actually backed,
handed to the frontend as data rather than left for the model to retype.

Phase 5's "Rendering" step (architecture.md): "critical figures reach the
user from evidence as a `facts` block in `Message.blocks`, next to the
existing findings panel. The model writes the explanation around them."
`findings` is a tool's own prose (``ToolResult.for_user``); `facts` is the
same turn's numbers, read back out of :class:`~agent.evidence.record.
EvidenceRecord.values` directly -- no retelling in between for a figure to
drift while being reworded.

Deliberately generic rather than per-dataset: this module has no knowledge of
what any one HRM/ERP provider's payload means, on purpose -- teaching it
would duplicate the per-dataset formatters `agent.tools.catalog.datasets`
already has, and this only needs to survive the payload shape changing under
it, not explain it. So it takes the conservative subset every payload agrees
on: top-level scalars. A nested dict (``coverage``) or a list (``watchlist``,
``periods``) is exactly the kind of thing a dataset's own formatter already
turns into prose or its own findings-panel row -- repeating it here as an
unlabelled number would be noise, not a fact.
"""
from numbers import Number

#: Keys that are structural rather than a figure a person would read as an
#: answer -- present on more than one dataset's payload, so excluded by name
#: rather than by type alone (``needs_company``/``periods_exist`` are
#: booleans, which would otherwise pass the scalar check below).
_EXCLUDED = frozenset({'needs_company', 'periods_exist', 'available', 'as_of'})


def _label(key):
    """``'on_leave'`` -> ``'On leave'``. Title-cased on the first word only --
    a metric name is not a heading, and every existing dataset formatter's
    own prose already lower-cases the rest."""
    words = key.replace('_', ' ').split()
    if not words:
        return key
    return ' '.join([words[0].capitalize(), *words[1:]])


def _formatted(value):
    """Round a float the same way the rest of this rollout does (see
    `payroll.periods`'s ``28.153000000000002`` fix) -- a fact is read once,
    not computed on, so a display rounding is correct here and nowhere
    upstream of it."""
    if isinstance(value, bool):
        return 'Yes' if value else 'No'
    if isinstance(value, float):
        return f'{round(value, 2):g}'
    return value


def build_facts(records):
    """One ``{'label': ..., 'value': ...}`` dict per top-level scalar across
    every :class:`~agent.evidence.record.EvidenceRecord` this turn produced,
    in the order the records themselves arrived (the same order their tool
    calls ran in). Duplicate labels across records are kept, not merged --
    two datasets can both have a ``rate``, and collapsing them would silently
    drop one turn's real figure."""
    facts = []
    for record in records:
        for key, value in (record.values or {}).items():
            if key in _EXCLUDED or not isinstance(value, (Number, str)):
                continue
            if isinstance(value, str) and not value.strip():
                continue
            facts.append({'label': _label(key), 'value': _formatted(value)})
    return facts
