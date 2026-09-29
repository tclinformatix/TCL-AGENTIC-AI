"""Whether an earlier lookup may answer a new request, instead of asking again.

The rule from the architecture doc, stated exactly: earlier evidence can
answer a new request only if scope and period match **exactly** and it is
inside the provider's ``ttl_seconds``. Anything else -- a wider scope, a
period that merely overlaps, a stale row -- and the tool runs again. Carried
findings (:mod:`agent.context`) stay as prose context for the model across a
follow-up; they are not evidence and this module has nothing to do with them.

Wired into :mod:`agent.tools.catalog.datasets` (``query_dataset``'s
``_fetch`` helper), the first real caller -- see that module for how a miss
falls through to a real fetch and a hit skips one entirely.
"""
from django.utils import timezone

from conversations.models import Evidence


def is_fresh(evidence, now=None):
    """Is this row still inside its own declared freshness window?

    ``ttl_seconds is None`` means the provider that produced it never caches
    (``AnalyticsProvider.cache_ttl = None`` on the HRM/ERP side) -- and a
    value nothing was willing to cache once is not reused later just because
    it is sitting in this table. That is a ``False`` here, not a ``0``: a
    zero-second ttl would at least be a real (if useless) window; ``None`` is
    the provider saying there isn't one.
    """
    if evidence.ttl_seconds is None:
        return False
    now = now or timezone.now()
    age = (now - evidence.retrieved_at).total_seconds()
    return age <= evidence.ttl_seconds


def find(conversation_id, provider, scope, period_start, period_end, now=None):
    """The most recent still-fresh :class:`Evidence` for this exact request.

    ``None`` when nothing matches -- the caller's answer to that is always
    "run the tool", never "answer without evidence". Scoped to one
    conversation on purpose: a fact fetched for one person's turn is not
    reused for a different conversation, even the same person's, because
    ``scope``/access can have changed between them and this module has no way
    to know that it has not.

    Matching is exact, not "close enough" -- a request for one location and a
    cached row for three including it are different questions, and treating
    the wider row as an answer to the narrower one would silently report on
    more than was asked, or (row narrower than the request) less.
    """
    candidates = (
        Evidence.objects
        .filter(
            conversation_id=conversation_id,
            provider=provider,
            period_start=period_start,
            period_end=period_end,
        )
        .exclude(ttl_seconds__isnull=True)
        .order_by('-retrieved_at')
    )
    now = now or timezone.now()
    for row in candidates:
        if row.scope != scope:
            continue
        if is_fresh(row, now=now):
            return row
    return None
