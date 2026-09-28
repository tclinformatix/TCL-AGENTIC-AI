"""Which ERP company an answer is about.

Every ERP list endpoint takes `company_id`, and it is **ERP's own**
`CompanyModelSnapShot.id` -- a UUID -- not the integer company id HRM issues.
The bridge between them is `reference_id`, which ERP stores as a string copy of
HRM's integer pk. Getting this wrong does not fail loudly: `company_id` is
validated against the caller's own companies, so a wrong-but-valid id returns a
different company's projects, correctly formatted and entirely wrong.

So resolution happens here, once, in Python:

1. Ask ERP which companies this caller may see (`project/utils/?static=true`,
   answered with **the caller's token**, so the list is theirs and not the
   service's).
2. One company -- the overwhelmingly common case -- is the answer.
3. Several: match `reference_id` against the company HRM says the caller is
   working in.
4. Still ambiguous: **ask**. A tool that guesses between two companies produces
   a confident answer about the wrong business unit, which is worse than a
   question.

The model is never asked to choose, and `company_id` is not a tool argument it
can supply -- it is in `executor.RESERVED_ARGUMENTS`' spirit even where the
executor does not know the name: a handler reads it from here or not at all.
"""
import logging

from .._erp_http import get

logger = logging.getLogger('nexora_ai.agent')

UTILS = '/api/project-management/project-management-utils/project/utils/'

#: Cache key on the ToolContext. One lookup per turn rather than one per tool:
#: a turn that finds a project, reads its BOQ and checks the budget would
#: otherwise ask ERP the same question three times.
_CACHE_ATTR = '_erp_companies'


class CompanyUnavailable(Exception):
    """ERP could not be asked. Becomes UNAVAILABLE, never DENIED."""


class CompanyAmbiguous(Exception):
    """Several companies and no way to tell which. Carries the choices."""

    def __init__(self, choices):
        self.choices = choices
        super().__init__('Several companies match.')


def companies_for(context):
    """Every ERP company this caller may see, as ``[{id, reference_id, name}]``."""
    cached = getattr(context, _CACHE_ATTR, None)
    if cached is not None:
        return cached

    try:
        payload = get(UTILS, context, {'static': 'true'})
    except Exception as exc:
        logger.warning('ERP company lookup failed: %s', exc)
        raise CompanyUnavailable(str(exc))

    raw = []
    if isinstance(payload, dict):
        found = payload.get('companies')
        if isinstance(found, dict):
            found = found.get('results') or found.get('data')
        if isinstance(found, list):
            raw = found

    companies = [
        {
            'id': str(row.get('id')),
            'reference_id': str(row.get('reference_id') or ''),
            'name': row.get('company_name') or 'Company',
        }
        for row in raw
        if isinstance(row, dict) and row.get('id')
    ]
    try:
        setattr(context, _CACHE_ATTR, companies)
    except AttributeError:
        # ToolContext is a plain dataclass, so this always works -- but a test
        # double might use __slots__, and a cache miss is not worth an error.
        pass
    return companies


def resolve_company(context, wanted=None):
    """The one ERP company id to scope this call by.

    ``wanted`` is a company name the user actually said, which is how an
    ambiguity gets settled: the tool reports the choices, the model asks, the
    user answers, and the tool is called again with their words. Matched the
    way `leave_self._match_policy` matches a leave type -- exact first, then a
    *single* partial. Two partial matches is still ambiguous, because picking
    the first of two plausible companies is the failure this function exists to
    prevent.

    Raises :class:`CompanyUnavailable` or :class:`CompanyAmbiguous`; callers
    turn those into results with :func:`company_problem`.
    """
    companies = companies_for(context)

    if not companies:
        raise CompanyUnavailable('ERP returned no companies for this user.')

    if wanted:
        needle = str(wanted).strip().lower()
        exact = [c for c in companies if c['name'].lower() == needle]
        if exact:
            return exact[0]['id']
        # An id pasted back from an earlier turn, or picked from a card.
        by_id = [c for c in companies if c['id'] == str(wanted).strip()]
        if by_id:
            return by_id[0]['id']
        partial = [c for c in companies if needle in c['name'].lower()]
        if len(partial) == 1:
            return partial[0]['id']

    if len(companies) == 1:
        return companies[0]['id']

    # HRM says which company this person is working in. Trusted only as a
    # tie-break, never over something the user just said.
    reference = str(getattr(context, 'company_reference_id', '') or '')
    if reference:
        matched = [c for c in companies if c['reference_id'] == reference]
        if len(matched) == 1:
            return matched[0]['id']

    raise CompanyAmbiguous(companies)


def company_problem(exc):
    """Turn a resolution failure into the right :class:`ToolResult`.

    Neither case is a card. A card is the machinery for consenting to a
    *write*, and nothing here writes -- `proposed()` would mark the turn
    mutating and send a read down the confirmation path. What an ambiguous read
    needs is a question, and the model asks questions perfectly well in prose:
    `agent.grounding` never blocks one, and the company names below came from a
    tool result, so naming them is grounded rather than invented.

    Imported lazily so this module stays importable without the results
    machinery loaded.
    """
    from ...results import invalid, unavailable

    if isinstance(exc, CompanyUnavailable):
        return unavailable(
            "The list of companies could not be read from ERP, so nothing was "
            "looked up. Tell the user to try again shortly."
        )

    names = ', '.join(company['name'] for company in exc.choices)
    return invalid(
        f"This user works in more than one company, so it is not clear which "
        f"one to look in: {names}.",
        note=(
            "Nothing was looked up. Ask which of those companies they mean, in "
            "one short sentence, and call the tool again with their answer as "
            "the company argument. Do not guess."
        ),
    )
