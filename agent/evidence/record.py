"""What a tool hands back for the ledger to persist as durable evidence.

A handler that looked something up real returns this alongside its
:class:`~agent.tools.results.ToolResult`, on the ``evidence`` field. It is
deliberately not the database row (:class:`conversations.models.Evidence`) --
a handler has no conversation, no message and no Django import reason to
exist; it knows what it asked and what came back, nothing about where this
turn's row will live. :mod:`agent.loop` is the only thing that turns one of
these into a row, once the message it belongs to is known.

The fields mirror the model's on purpose, field for field, so building a row
from a record is a straight copy rather than a translation somebody has to
get right twice.
"""
from dataclasses import dataclass, field


@dataclass(frozen=True)
class EvidenceRecord:
    """One real lookup, before it has anywhere to live.

    ``provider`` is the identity :mod:`agent.evidence.reuse` matches on --
    the source system's own dataset/provider key (``'attendance.summary'``,
    matching ``dashboard.core.provider.PROVIDERS``), not the AI tool that
    asked. ``scope``, ``period_start`` and ``period_end`` complete that
    identity; see the model's docstring for why all four must agree exactly
    before an earlier lookup may answer a new request.
    """

    provider: str
    service: str = ''
    tool_name: str = ''
    params: dict = field(default_factory=dict)
    scope: dict = field(default_factory=dict)
    period_start: object = None
    period_end: object = None
    #: When the source service computed this, as a timezone-aware datetime --
    #: not when this row is written, which is the whole point of keeping the
    #: two apart. See the model docstring.
    computed_at: object = None
    #: The provider's own cache TTL, in seconds, at the moment this was
    #: fetched. ``None`` means "never cache" and is never reused -- see
    #: :func:`agent.evidence.reuse.is_fresh`.
    ttl_seconds: object = None
    metric_version: str = ''
    values: dict = field(default_factory=dict)
    coverage: object = None
    #: ids (as strings) of other Evidence rows this one was computed from.
    derived_from: tuple = field(default_factory=tuple)
