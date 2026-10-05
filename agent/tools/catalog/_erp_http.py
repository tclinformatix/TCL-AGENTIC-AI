"""Talking to ERP, the same way every time.

The sibling of :mod:`._http`, and deliberately a copy of its shape rather than
a generalisation of it. Two services, two vocabularies: HRM answers
``{'data': ...}`` and ``{'requests': [...]}``, ERP paginates as
``{'count', 'results'}`` and wraps errors differently. A single client
parameterised over both would be a set of ``if service == 'erp'`` branches
pretending to be an abstraction.

This is the **first ERP consumer in this service**. ``service_gateway/erp.py``
has been wired and configured since the gateway was written and had no callers
until now, so two things are worth knowing before adding to it.

**The mesh contract is the shared secret, not the pair secret.** ERP verifies in
``sync_consumer/authentication.py``, which reads ``SERVICE_AUTH_SECRET`` --
``signing='shared'``, the default. See ``CLAUDE.md`` §2; signing with the wrong
one gives a 401 that explains nothing.

**An ERP outage degrades an answer; it must not stop one.** Unlike HRM, ERP is
not on the authentication path, so every failure here becomes ``UNAVAILABLE``
and the assistant says it could not read the project -- never that the project
does not exist. Those are different sentences and a user acts differently on
each.
"""
import logging
from decimal import Decimal, InvalidOperation

from service_gateway.erp import erp

logger = logging.getLogger('nexora_ai.agent')

#: Someone is waiting on a cursor. Matches :mod:`._http` for the same reason:
#: a tool that takes twenty seconds to fail has already ruined the reply.
TIMEOUT = 12
RETRIES = 0

#: Writes get longer. An ERP bulk commit walks every row inside one
#: transaction, and a BOQ is forty of them. Still no retries -- a POST that
#: timed out may have landed, and a second attempt would import the BOQ twice.
WRITE_TIMEOUT = 25

#: Starting a bulk job is not the same as running one: the job body is handed
#: to a worker and the call returns 202 immediately. This is the ceiling on
#: *accepting* the rows, so it sits between the two above.
JOB_TIMEOUT = 20


def get(path, context, params=None, timeout=TIMEOUT):
    """A GET to ERP as the caller. Raises for the executor to interpret."""
    return erp.get(
        path,
        params=params or {},
        user_token=context.user_token,
        timeout=timeout,
        retries=RETRIES,
    )


def post(path, context, data=None, params=None, timeout=WRITE_TIMEOUT):
    """A POST to ERP as the caller.

    Reached from :mod:`agent.tools.confirmed` -- a click -- for anything that
    writes. The exception is starting a bulk *validation* job, which writes
    nothing anybody can see: it parses rows and records a verdict, and the
    import itself needs a second, separate call that only a click makes.
    """
    return erp.post(
        path,
        data=data or {},
        params=params or {},
        user_token=context.user_token,
        timeout=timeout,
        retries=RETRIES,
    )


def patch(path, context, data=None, params=None):
    """A PATCH to ERP as the caller."""
    return erp.patch(
        path,
        data=data or {},
        params=params or {},
        user_token=context.user_token,
        timeout=WRITE_TIMEOUT,
        retries=RETRIES,
    )


# ---------------------------------------------------------------------------
# Reading what came back
# ---------------------------------------------------------------------------

def rows(payload, *keys):
    """The list inside an ERP response, whichever shape it used.

    ``None`` means "this response could not be read" and an empty list means
    "there are none". Keeping those apart is the whole point -- see
    :mod:`agent.tools.results`. A handler that collapses them tells somebody
    their company has no projects when in fact ERP returned something
    unexpected.

    Five shapes, because ERP uses five. The fifth -- a named key holding a
    *paged envelope* rather than a list -- is what `MetadataBuilder.add_queryset`
    produces, so every `.../utils/` endpoint answers in it:

        {"project_works": {"count": 3, "next": null, "results": [...]}}

    That one was missing here and hand-unwrapped in
    `agent/tools/catalog/erp/create.py::_options` instead, which is the
    duplication that let it be missing: the work list read as *unreadable*,
    and the BOQ review screen told people their project had no works when it
    had three.
    """
    if payload is None:
        return None
    if isinstance(payload, list):
        return payload

    if not isinstance(payload, dict):
        return None

    # DRF pagination, which is what most ERP list endpoints return.
    if isinstance(payload.get('results'), list):
        return payload['results']

    for source in (payload, payload.get('data')):
        if not isinstance(source, dict):
            continue
        for key in keys:
            found = _named(source, key)
            if found is not None:
                return found

    body = payload.get('data')
    if isinstance(body, list):
        return body
    if isinstance(body, dict) and isinstance(body.get('results'), list):
        return body['results']

    return None


def _named(source, key):
    """One key of a response: a list, or the paged envelope around one."""
    value = source.get(key)
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        # `results` first: an envelope carrying an **empty** one is a real
        # answer -- "none of these" -- and must not fall through to `data` and
        # come back as None, which is this module's word for unreadable. The
        # two produce opposite sentences.
        if isinstance(value.get('results'), list):
            return value['results']
        if isinstance(value.get('data'), list):
            return value['data']
    return None


#: ERP clamps ``page_size`` to this whatever is asked for (see
#: ``system_manager/utils/pagination_utils.py``). Asking for 500 and reading
#: one page is how a 140-line BOQ was reported as 100 lines with a short total.
PAGE_SIZE = 100

#: A ceiling on one read, so a list that keeps answering cannot hold a chat
#: reply open. 2,000 rows is far past anything a person reads in a chat.
MAX_PAGES = 20


def fetch_all(path, context, params, *keys, fetch=None, max_pages=MAX_PAGES):
    """Every row of a paginated ERP list: ``(rows, total, truncated)``.

    ``rows`` is ``None`` when the first page could not be read -- the same
    "unreadable, not empty" meaning as :func:`rows`. ``total`` is ERP's own
    count, so a caller can say "showing N of M" truthfully. ``truncated`` is
    true only when the ceiling stopped the read early.

    ``fetch`` is the caller's own ``get``, passed in so a test that patches
    ``module.get`` still intercepts every page.
    """
    fetch = fetch or get
    query = dict(params or {})
    query['page_size'] = PAGE_SIZE
    query.pop('page', None)

    payload = fetch(path, context, query)
    found = rows(payload, *keys)
    if found is None:
        return None, 0, False

    collected = list(found)
    total = total_count(payload, collected)
    page = 1
    while len(collected) < total and page < max_pages:
        page += 1
        more = rows(fetch(path, context, {**query, 'page': page}), *keys)
        if not more:
            break
        collected.extend(more)

    return collected, max(total, len(collected)), len(collected) < total


def body(payload):
    """The object inside a response, whether or not it is wrapped in ``data``."""
    if not isinstance(payload, dict):
        return {}
    inner = payload.get('data')
    return inner if isinstance(inner, dict) else payload


def total_count(payload, found):
    """How many rows exist, not just how many this page carried.

    ERP paginates two ways. `system_manager/utils/pagination_utils.Pagination`
    puts ``count`` at the top; `CustomPageNumberPagination` -- every inventory
    and requisition list -- puts it at ``pagination.total_count`` and has no
    ``count`` at all. Reading only the first made a 240-transfer list report
    its first page as the total, and :func:`fetch_all` stop after it.
    """
    if isinstance(payload, dict):
        for source in (payload, payload.get('data') or {}):
            if not isinstance(source, dict):
                continue
            if isinstance(source.get('count'), int):
                return source['count']
            pagination = source.get('pagination')
            if isinstance(pagination, dict) and isinstance(pagination.get('total_count'), int):
                return pagination['total_count']
    return len(found or ())


def clean(value, fallback='—'):
    """A value as a short string, or a dash. Never the literal ``None``."""
    if value is None or value == '':
        return fallback
    return str(value)


def name(row, *keys, fallback='—'):
    """The first readable label among ``keys``, flattening nested objects."""
    if not isinstance(row, dict):
        return fallback
    for key in keys:
        value = row.get(key)
        if isinstance(value, dict):
            for inner in ('name', 'title', 'label', 'project_name', 'item_name'):
                if value.get(inner):
                    return str(value[inner])
            continue
        if value not in (None, ''):
            return str(value)
    return fallback


def number(value):
    """A :class:`~decimal.Decimal`, or ``None`` if it is not one.

    Decimal rather than float, and that is not fussiness. These are money and
    quantities that get summed and compared against a BOQ line; binary floating
    point turns 0.1 + 0.2 into a figure that fails an equality check a person
    would expect to pass, and the comparison here decides whether a budget is
    reported as fitting.
    """
    if value is None or value == '':
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None


def money(value, fallback='—'):
    """A Decimal rendered the way a person reads taka: ``1,235,871.65``.

    Formatted here rather than by the model. `agent.interactions.Fact` puts it
    plainly: numbers the user is about to act on must not have been through a
    language model.
    """
    amount = number(value)
    if amount is None:
        return fallback
    quantised = amount.quantize(Decimal('0.01'))
    return f'{quantised:,}'


def quantity(value, fallback='—'):
    """A quantity without trailing zeros: ``873.34``, ``49``, not ``49.000``."""
    amount = number(value)
    if amount is None:
        return fallback
    normalised = amount.normalize()
    # normalize() renders whole numbers in exponent form (1E+3). Undo that.
    if normalised == normalised.to_integral_value():
        normalised = normalised.quantize(Decimal('1'))
    return f'{normalised:,f}'
