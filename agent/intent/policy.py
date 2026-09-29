"""What to do about what the interpreter could not resolve.

The interpreter (:mod:`agent.intent.interpreter`) names what it is unsure
about and how sure it needs to be (:class:`~agent.intent.spec.RequestSpec`'s
``unresolved``, each a ``{field, consequence}`` pair). This module turns
that list into one decision for the turn, in Python -- the interpreter
proposes a consequence per field, but only this module decides what actually
happens, so a model that mislabels its own uncertainty cannot talk its way
past the one rule that matters here: **a write is never assumed into**.

The four consequences, and what each does:

``context``
    Something upstream (eventually :mod:`agent.work.state`) is expected to
    already know this. Nothing to do here -- not a question, not an
    assumption, just proceed.
``assume``
    Proceed, and remember the field was filled in rather than stated, so the
    reply can say "Assumed: ...". **Only honoured on a read.** A model that
    marks a field ``assume`` on a mutating turn gets a question instead --
    see :func:`decide`'s docstring for why this is not the interpreter's
    call to make.
``ask``
    Stop and ask about this field before doing anything else.
``must_resolve_before_write``
    The turn may still look something up, but must never preview or confirm
    a write while this is unresolved.

At most **one** field is surfaced to ask about per turn, in the order the
interpreter listed them -- "one focused question", not a form dumped on
someone who asked a simple thing. The rest wait for the next turn once this
one is answered.
"""
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Decision:
    """What this turn should do about its own uncertainty."""

    #: The one field to ask about, or ``None`` if nothing needs asking.
    ask_field: str = None
    #: Fields the turn is proceeding on despite being inferred, not stated --
    #: for the reply to disclose ("Assumed: ...").
    assumed: tuple = field(default_factory=tuple)
    #: A write must not be previewed or confirmed this turn.
    blocked_write: bool = False

    @property
    def can_proceed(self):
        """May the turn do anything at all before an answer comes back?"""
        return self.ask_field is None


def decide(spec):
    """The :class:`Decision` for one :class:`~agent.intent.spec.RequestSpec`.

    ``assume`` is only honoured when ``spec.mutating`` is false. The
    interpreter's own ``consequence`` label is a *proposal*, read from a
    model's guess at how much the answer matters -- it is exactly the kind
    of judgement §3 of this project's design keeps out of the model's hands
    for anything that changes a record. A mutating turn that asked to
    ``assume`` a field is therefore asked about it instead, same as if the
    interpreter had said ``ask`` in the first place. This is the one place
    in the table where the *declared* consequence and the *applied* one can
    differ, and it only ever differs in the stricter direction.
    """
    ask_field = None
    assumed = []
    blocked_write = False

    for item in spec.unresolved:
        consequence = item['consequence']

        if consequence == 'context':
            continue

        if consequence == 'must_resolve_before_write':
            if spec.mutating:
                blocked_write = True
                if ask_field is None:
                    ask_field = item['field']
            continue

        if consequence == 'assume':
            if spec.mutating:
                if ask_field is None:
                    ask_field = item['field']
            else:
                assumed.append(item['field'])
            continue

        if consequence == 'ask':
            if ask_field is None:
                ask_field = item['field']
            continue

    return Decision(ask_field=ask_field, assumed=tuple(assumed), blocked_write=blocked_write)
