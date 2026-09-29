"""Deterministic deltas and rankings over numbers a service already computed.

The project rule this exists for: "Python computes deltas, percent change,
ranking; the model never does arithmetic." A model asked to say whether 63.8%
is better or worse than 58.2%, and by how much, gets it wrong often enough
that the comparison has to be computed once, here, and handed to the model as
a fact rather than as two numbers to subtract.

Built early -- this is Phase 4's module in the architecture doc
(``docs/claude-tasks/ai-request-understanding/architecture.md``), landing now
because :mod:`agent.tools.catalog.datasets`'s ``compare`` argument needs it
before the rest of Phase 4 (the evidence store, reuse, freshness) does. That
larger piece is still unbuilt; what is here is only the pure arithmetic, with
no storage and no dependency on anything that hasn't landed yet.
"""
from dataclasses import dataclass


@dataclass(frozen=True)
class Delta:
    """One number, compared against its own earlier value."""

    value: float
    direction: str  # 'up' | 'down' | 'flat'

    def phrase(self, unit=''):
        """"+5.3 points" / "-2 days" / "no change" -- for a sentence, not a
        table. ``unit`` is appended with a leading space when given."""
        if self.direction == 'flat':
            return 'no change'
        sign = '+' if self.direction == 'up' else '-'
        magnitude = abs(self.value)
        text = f'{magnitude:g}'
        if unit:
            text += f' {unit}'
        return f'{sign}{text}'


def delta(current, previous):
    """A :class:`Delta`, or ``None`` when either side has nothing to compare.

    ``None`` is not zero. A group that has no prior-period figure at all
    (a department that did not exist last quarter) must never be reported as
    "no change" -- that is a specific, false claim about stability that
    nothing here actually observed.
    """
    if current is None or previous is None:
        return None
    change = current - previous
    direction = 'flat' if change == 0 else ('up' if change > 0 else 'down')
    return Delta(value=change, direction=direction)


def rank_declines(pairs):
    """``pairs``: ``(label, current, previous)`` triples -> worst decline first.

    "Worst" is the most negative delta. Pairs with nothing to compare against
    (see :func:`delta`) sort **last**, never first -- a missing comparison
    must not be mistaken for the biggest drop, which is exactly the reading a
    naive sort-by-``None`` would produce.

    Returns ``[(label, Delta | None), ...]``, same length and order-of-ties as
    the input, so a caller that wants the top few can just slice it.
    """
    scored = [(label, delta(current, previous)) for label, current, previous in pairs]
    scored.sort(key=lambda item: (item[1] is None, item[1].value if item[1] else 0))
    return scored
