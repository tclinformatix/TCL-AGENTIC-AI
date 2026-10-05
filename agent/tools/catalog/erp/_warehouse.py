"""Turning what a person called a warehouse into the id ERP knows it by.

Every ERP stock endpoint filters by warehouse **UUID** -- `stock/balance/fetch/`
reads `warehouse`, the transfer list `source_warehouse`, the requisition list
`from_store`, the analytics query `warehouse` -- and nobody says a UUID. They
say "JS.R", which is a code someone typed, or "Jashore site store", which is
the name. Either is the same warehouse.

Without this the warehouse simply fell out of the question: the stock tool had
no argument for it, the executor dropped the word, and the user was given the
whole company's stock with an apology for not narrowing it.

Matching is done in Python against ERP's own list, the same three outcomes as
`._find` for projects:

* an exact code or name (punctuation and case ignored, so "JS.R", "jsr" and
  "JS-R" are one code) -- use it;
* nothing -- say so, naming what was searched for;
* **several -- ask**, listing them as the screen does, ``code - name``.

The list is the one the Stock Management page offers
(`stock/balance/utils/`): warehouses in the company **and in the caller's
locations**, so a warehouse the user could not pick on screen cannot be picked
here either.
"""
import re

from .._erp_http import clean, get, rows

#: `{warehouses: [{id, code, name}]}` -- scoped to the caller's locations.
BALANCE_UTILS = '/api/inventory-management/stock/balance/utils/'

#: Candidates named back when a term is ambiguous.
NAME_LIMIT = 6

_CACHE_ATTR = '_erp_warehouses'
_NOT_ALNUM = re.compile(r'[^0-9a-z]+')


class WarehouseProblem(Exception):
    """Could not settle on one warehouse. Carries the sentence to say."""

    def __init__(self, message, note='', unavailable=False):
        super().__init__(message)
        self.message = message
        self.note = note
        self.unavailable = unavailable


def _squash(text):
    """``JS.R`` -> ``jsr``. Codes are typed with whatever separator came to hand."""
    return _NOT_ALNUM.sub('', clean(text, '').lower())


def label(row):
    """``JS.R - Jashore Site Store``, as the warehouse dropdown shows it."""
    code, name = clean(row.get('code'), ''), clean(row.get('name'), '')
    return f'{code} - {name}' if code and name else (code or name or 'Warehouse')


def warehouses_for(context, company_id, fetch=None):
    """The caller's warehouses in this company, ``[{id, code, name}]``, or ``None``."""
    cache = getattr(context, _CACHE_ATTR, None)
    if isinstance(cache, dict) and company_id in cache:
        return cache[company_id]

    read = fetch or get
    try:
        payload = read(BALANCE_UTILS, context, {'company_id': company_id})
    except Exception:
        return None
    found = rows(payload, 'warehouses')
    if found is None:
        return None
    result = [
        {'id': str(row['id']), 'code': clean(row.get('code'), ''),
         'name': clean(row.get('name'), '')}
        for row in found if isinstance(row, dict) and row.get('id')
    ]
    try:
        if not isinstance(cache, dict):
            cache = {}
            setattr(context, _CACHE_ATTR, cache)
        cache[company_id] = result
    except AttributeError:
        pass
    return result


def resolve_warehouse(context, company_id, wanted, fetch=None):
    """The warehouse ``{id, code, name}`` the user meant, or raise :class:`WarehouseProblem`."""
    term = (wanted or '').strip()
    if not term:
        raise WarehouseProblem('No warehouse was given.')

    found = warehouses_for(context, company_id, fetch=fetch)
    if found is None:
        raise WarehouseProblem(
            'The warehouse list could not be read from ERP, so the warehouse '
            'could not be identified.',
            note='Tell the user to try again shortly.', unavailable=True,
        )
    if not found:
        raise WarehouseProblem(
            'This user has no warehouses they can see in this company.',
            note='Say so plainly. Do NOT give a company-wide figure instead.',
        )
    return match_warehouse(found, term)


def match_warehouse(found, wanted):
    """One of ``found`` (``[{id, code, name}]``), or raise :class:`WarehouseProblem`.

    Separate from the fetch so a caller holding a narrower list -- the
    warehouses of one project, on the material issue card -- matches the same
    way.
    """
    term = (wanted or '').strip()

    # A pasted id, from an earlier card or answer.
    by_id = [w for w in found if w['id'] == term]
    if by_id:
        return by_id[0]

    needle = _squash(term)
    if not needle:
        raise WarehouseProblem(f'"{term}" is not a warehouse name or code.')

    exact = [w for w in found if needle in (_squash(w['code']), _squash(w['name']))]
    if len(exact) == 1:
        return exact[0]
    # Two warehouses sharing a name is possible (codes are unique, names are
    # not); a code match then settles it.
    by_code = [w for w in exact if _squash(w['code']) == needle]
    if len(by_code) == 1:
        return by_code[0]

    pool = exact or [w for w in found
                     if needle in _squash(w['code']) or needle in _squash(w['name'])]
    if len(pool) == 1:
        return pool[0]
    if not pool:
        known = '; '.join(label(w) for w in found[:NAME_LIMIT])
        more = f' and {len(found) - NAME_LIMIT} more' if len(found) > NAME_LIMIT else ''
        raise WarehouseProblem(
            f'No warehouse this user can see matches "{term}".',
            note=f'Tell the user exactly that. Their warehouses include: '
                 f'{known}{more}. Do NOT give a company-wide figure instead, '
                 f'and do NOT invent a warehouse.',
        )

    named = '; '.join(label(w) for w in pool[:NAME_LIMIT])
    more = f' and {len(pool) - NAME_LIMIT} more' if len(pool) > NAME_LIMIT else ''
    raise WarehouseProblem(
        f'"{term}" matches {len(pool)} warehouses, so it is not clear which one '
        f'is meant.',
        note=f'Ask the user which of these they mean: {named}{more}. Do NOT '
             f'pick one yourself.',
    )


def warehouse_problem(exc):
    """A :class:`WarehouseProblem` as the right :class:`ToolResult`."""
    from ...results import invalid, unavailable

    if exc.unavailable:
        return unavailable(exc.message, note=exc.note)
    return invalid(exc.message, note=exc.note)
