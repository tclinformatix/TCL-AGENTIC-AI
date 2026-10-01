"""Reading a budget against the BOQ line it is meant to fit inside.

A `BOQBudgetingHeader` hangs off exactly one `BOQHeaderLineItem`, and the
question people actually ask is not "what is in the budget" but "does it fit" —
so this tool answers both at once: the planned total, the BOQ line's estimated
cost, and the gap between them.

Two arithmetic facts worth stating, because getting either wrong produces a
confident wrong number:

* **`consumption` is a subset of `committed`, not a separate spend.** ERP's own
  serializer says so: `open_commitment = committed - consumption` and
  `available = planned - committed`. Adding consumption to committed would
  double-count everything already issued.
* **The fit is planned vs the BOQ line's estimated cost**, not vs the project
  value and not vs the whole BOQ. A budget is per line.

And one about asking ERP, learned from a wrong answer a user was given:

* **ERP ignores a filter it does not recognise.** The budget list reads
  `boq_budgeting_header_code` (and filters on the *BOQ* code with it). This
  module once sent `boq_header_code`; ERP dropped it, returned every budget in
  the company, and "895 budget items under this BOQ" was reported for a line
  that had a handful. Every filter sent here is therefore checked again on the
  rows that come back (`_matching`), so a filter ERP did not apply produces a
  short list rather than a whole company.
"""
from decimal import Decimal

from agent import links

from ...registry import Scope, ToolSpec, register_tool
from ...results import empty, invalid, layout, ok, unavailable
from .._erp_http import (clean, fetch_all, get, money, number, quantity, rows)
from ._scope import CompanyAmbiguous, CompanyUnavailable, company_problem, resolve_company

HEADERS = ('/api/project-management/budgeting-and-estimation/'
           'boq-budgeting-header/fetch-boq-budgeting-header/')
LINES = ('/api/project-management/budgeting-and-estimation/'
         'boq-budgeting-line/fetch-company-boq-budgeting-line/')
BOQ_LINES = ('/api/project-management/boq-management/boq-header-line-items/'
             'fetch-company-boq-header-line-items/')

LIST_LIMIT = 60


def budget_status(arguments, context):
    """Budget items of one budget or one BOQ line, or the budgets under a BOQ."""
    try:
        company_id = resolve_company(context, arguments.get('company'))
    except (CompanyUnavailable, CompanyAmbiguous) as exc:
        return company_problem(exc)

    header_id = (arguments.get('budget_id') or '').strip()
    item_code = (arguments.get('boq_item_code') or '').strip()
    boq_code = (arguments.get('boq_code') or '').strip()
    project_code = (arguments.get('project_code') or '').strip()

    # ``BOQI-...`` is a BOQ *line* and ``BOQH-...`` is the BOQ it sits on. They
    # differ by one letter and users paste either into whichever slot the model
    # picked, so the code decides, not the argument name.
    if boq_code.upper().startswith('BOQI-') and not item_code:
        item_code, boq_code = boq_code, ''

    if not (header_id or item_code or boq_code or project_code):
        return invalid(
            "Nothing was given to look up. Use boq_summary to find the BOQ "
            "first, then call this with its code."
        )

    if header_id:
        return _budget_items(
            context, company_id, {'boq_budgeting_header_id': header_id},
            header_id=header_id,
        )
    if item_code:
        return _for_boq_line(context, company_id, item_code)
    return _budgets_for(context, company_id, boq_code, project_code)


def _matching(found, boq_code, project_code):
    """Only the rows that really belong to what was asked for.

    See the module docstring. ERP's rows carry their own BOQ and project code,
    so the answer can be checked rather than trusted.
    """
    kept = []
    for row in found:
        if boq_code and str(row.get('boq_header_code') or '').casefold() != boq_code.casefold():
            continue
        if (project_code and row.get('boq_header_project_code') is not None
                and str(row.get('boq_header_project_code')).casefold() != project_code.casefold()):
            continue
        kept.append(row)
    return kept


def _budgets_for(context, company_id, boq_code, project_code):
    params = {'company_id': company_id}
    if project_code:
        params['project_code'] = project_code
    if boq_code:
        # ERP's name for "the BOQ code these budgets sit under". Not
        # `boq_header_code` -- see the module docstring.
        params['boq_budgeting_header_code'] = boq_code

    found, _total, truncated = fetch_all(
        HEADERS, context, params, 'boq_budgeting_headers', 'headers', fetch=get,
    )
    if found is None:
        return unavailable(
            "ERP returned a budget list this assistant could not read."
        )
    found = _matching(found, boq_code, project_code)

    scope = f'BOQ {boq_code}' if boq_code else f'project {project_code}'
    if not found:
        return empty(
            f'There are no budgets under {scope} yet.',
            references=(links.budget_list(),),
        )

    total = len(found)
    lines = []
    for row in found[:LIST_LIMIT]:
        versions = row.get('boq_budget_versions') or []
        latest = versions[0] if versions else {}
        lines.append(
            f"- {clean(row.get('title'))}: "
            f"{clean(row.get('status_display'))}"
            + (f", version {clean(latest.get('version_no'))}" if latest else '')
            + f" (budget_id {clean(row.get('id'))})"
        )
    more = ''
    if total > LIST_LIMIT:
        more = f'\n(showing {LIST_LIMIT} of {total}; {total - LIST_LIMIT} more are not listed here)'
    if truncated:
        more += '\nNot every budget could be read, so this count may be short.'

    return ok(
        f'{total} budget(s) under {scope}. Each is one budget covering one BOQ '
        f'line, not one budget item:\n' + '\n'.join(lines) + more,
        note=(
            'These are BUDGETS (one per BOQ line), not budget items. To count '
            'or list the budget items inside one, call this again with its '
            'budget_id, or with boq_item_code for a BOQ line.'
        ),
        data=found,
        display=layout(
            title=f'Budgets under {scope}',
            facts=[('Budgets', total)],
            columns=('Budget', 'Status', 'Version'),
            rows=[
                [clean(row.get('title')), clean(row.get('status_display')),
                 clean(((row.get('boq_budget_versions') or [{}])[0]).get('version_no'))]
                for row in found
            ],
            notes=['Each budget covers one BOQ line.'],
        ),
        references=links.references(links.budget_list()),
    )


def _find_boq_line(context, company_id, item_code):
    """The BOQ line with exactly this code, or ``None``."""
    payload = get(BOQ_LINES, context, {
        'company_id': company_id, 'search': item_code, 'page_size': 20,
    })
    for row in rows(payload, 'boq_header_line_items') or []:
        if str(row.get('code') or '').strip().casefold() == item_code.casefold():
            return row
    return None


def _for_boq_line(context, company_id, item_code):
    line = _find_boq_line(context, company_id, item_code)
    if line is None:
        return invalid(
            f'No BOQ line with the code {item_code} was found.',
            note='Ask the user to check the code. Do not guess another one.',
        )

    label = clean(line.get('item_name') or line.get('description'))[:60]
    header_id = line.get('boq_budgeting_header_pk')
    if not header_id:
        return empty(
            f'BOQ line {item_code} ({label}) has no budget yet, so it has 0 '
            f'budget items.',
            references=(links.budget_list(),),
        )

    return _budget_items(
        context, company_id,
        {'boq_header_line_item_pk': line.get('id'),
         'boq_budgeting_header_id': header_id},
        header_id=header_id,
        subject=f'BOQ line {item_code} ({label})',
        estimated=number(line.get('estimated_cost')),
    )


def _flatten(found):
    """ERP's budget lines as a flat list, whichever way they arrived.

    The company list does not return rows. It returns them grouped twice --

        {"item_types": [{"raw_material": [{"Cement": {"data": [row, ...]}}],
                         "total_cost": ..., "total_quantity": ...}],
         "page_total": {...}, "grand_total": {...}}

    -- and until this was written the handler read that as "unreadable", so a
    budget's lines could never actually be shown. A plain list is still
    accepted, because that is what the detail endpoints answer with.
    """
    if isinstance(found, list):
        return [row for row in found if isinstance(row, dict)]
    if not isinstance(found, dict):
        return None

    flat = []
    for group in found.get('item_types') or []:
        if not isinstance(group, dict):
            continue
        for key, categories in group.items():
            if key in ('total_cost', 'total_quantity') or not isinstance(categories, list):
                continue
            for category in categories:
                if not isinstance(category, dict):
                    continue
                for bucket in category.values():
                    if isinstance(bucket, dict) and isinstance(bucket.get('data'), list):
                        flat.extend(r for r in bucket['data'] if isinstance(r, dict))
    return flat


def _read_lines(context, params):
    """Every budget line for ``params``: ``(rows, total, truncated)``."""
    collected, total, page = [], 0, 0
    while page < 20:
        page += 1
        payload = get(LINES, context, {**params, 'page_size': 100, 'page': page})
        if not isinstance(payload, dict):
            return None, 0, False
        body = payload.get('data') if isinstance(payload.get('data'), dict) else payload
        found = _flatten(body.get('results'))
        if found is None:
            found = _flatten(rows(payload, 'boq_budgeting_lines', 'lines'))
        if found is None:
            return None, 0, False
        collected.extend(found)
        count = body.get('count')
        total = count if isinstance(count, int) else len(collected)
        if not found or len(collected) >= total:
            break
    return collected, max(total, len(collected)), len(collected) < total


def _latest_version(found):
    """Only the newest version's lines.

    The company list returns every version of a budget unless told otherwise,
    and a revision copies the lines forward -- so a budget revised once would
    be counted, and totalled, twice.
    """
    versions = {}
    for row in found:
        number_ = number(row.get('boq_budgeting_header_version'))
        if number_ is not None:
            versions[id(row)] = number_
    if len(set(versions.values())) < 2:
        return found
    newest = max(versions.values())
    return [row for row in found if versions.get(id(row)) == newest]


def _label(value, *keys):
    """A nested ERP object as its readable name."""
    if isinstance(value, dict):
        for key in keys:
            if value.get(key):
                return str(value[key])
        return '—'
    return clean(value)


def _budget_items(context, company_id, filters, header_id, subject='', estimated=None):
    found, total, truncated = _read_lines(
        context, {'company_id': company_id, **filters},
    )
    if found is None:
        return unavailable(
            "ERP returned the budget lines in a shape this assistant could not "
            "read."
        )
    if not found:
        about = subject or 'That budget'
        return empty(
            f'{about} has no budget items yet — nothing has been planned '
            f'against the BOQ item.',
            references=(links.budget(header_id, company_id),
                        links.budget_list()),
        )

    found = _latest_version(found)

    planned = Decimal('0')
    consumed = Decimal('0')
    committed = Decimal('0')
    by_type = {}

    for row in found:
        cost = number(row.get('planned_cost'))
        if cost is None:
            qty, rate = number(row.get('planned_quantity')), number(row.get('planned_rate'))
            cost = qty * rate if (qty is not None and rate is not None) else Decimal('0')
        planned += cost

        kind = clean(row.get('boq_item_type'), 'other').replace('_', ' ')
        by_type[kind] = by_type.get(kind, Decimal('0')) + cost

        # Value, not quantity: a quantity sum across kilograms, cubic metres
        # and man-days is a number with no meaning.
        rate = number(row.get('planned_rate')) or Decimal('0')
        consumed += (number(row.get('consumption')) or Decimal('0')) * rate
        committed += (number(row.get('committed_quantity')) or Decimal('0')) * rate

    mix = ', '.join(
        f'{money(amount)} {kind}' for kind, amount in sorted(by_type.items())
    )

    lines = []
    for row in found[:LIST_LIMIT]:
        unit = _label(row.get('unit'), 'symbol', 'name')
        lines.append(
            f"- {_label(row.get('boq_item'), 'name', 'item_name', 'sku')}: "
            f"{quantity(row.get('planned_quantity'))} {'' if unit == '—' else unit}"
            f" @ {money(row.get('planned_rate'))} = {money(row.get('planned_cost'))}"
        )
    more = ''
    if len(found) > LIST_LIMIT:
        more = (f'\n(showing {LIST_LIMIT} of {len(found)} budget items; '
                f'{len(found) - LIST_LIMIT} more are not listed here)')
    if truncated:
        more += (f'\nOnly {len(found)} of {total} budget items could be read, '
                 f'so the totals cover those only.')

    title = clean((found[0] or {}).get('boq_budgeting_header_title'))
    version = clean((found[0] or {}).get('boq_budgeting_header_version'))
    opening = (f'{subject} has {len(found)} budget item(s) in budget "{title}" '
               f'(version {version})' if subject else
               f'Budget "{title}" (version {version}) has {len(found)} line(s)')

    fit = ''
    if estimated is not None:
        gap = estimated - planned
        fit = (f'\nThe BOQ line is estimated at {money(estimated)}, so the budget is '
               + (f'{money(gap)} under it.' if gap >= 0 else f'{money(-gap)} over it.'))

    return ok(
        f'{opening} planned at {money(planned)} — {mix}.\n'
        + '\n'.join(lines) + more
        + f'\nCommitted so far {money(committed)}, of which {money(consumed)} '
          f'has actually been issued.' + fit,
        note=(
            'Committed already includes what has been issued — do not add them '
            'together.'
        ),
        data=found,
        display=layout(
            title=subject or f'Budget "{title}"',
            facts=[
                ('Budget items', len(found)),
                ('Planned', money(planned)),
                ('BOQ line value', money(estimated) if estimated is not None else ''),
                ('Under budget' if estimated is not None and estimated >= planned
                 else 'Over budget',
                 money(abs(estimated - planned)) if estimated is not None else ''),
                ('Committed', money(committed)),
                ('Issued', money(consumed)),
            ],
            columns=('Item', 'Type', 'Qty', 'Unit', 'Rate', 'Cost'),
            align=('left', 'left', 'right', 'left', 'right', 'right'),
            rows=[
                [_label(row.get('boq_item'), 'name', 'item_name', 'sku'),
                 clean(row.get('boq_item_type'), 'other').replace('_', ' '),
                 quantity(row.get('planned_quantity')),
                 '' if _label(row.get('unit'), 'symbol', 'name') == '—'
                 else _label(row.get('unit'), 'symbol', 'name'),
                 money(row.get('planned_rate')), money(row.get('planned_cost'))]
                for row in found
            ],
            notes=[f'Budget "{title}", version {version}.',
                   (f'Only {len(found)} of {total} budget items could be read, '
                    f'so the totals cover those only.') if truncated else ''],
        ),
        references=links.references(
            links.budget(header_id, company_id), links.budget_list(),
        ),
    )


# ---------------------------------------------------------------------------

COMPANY_ARG = {
    'type': 'string',
    'description': (
        'Which company, by name. Only needed if the user works in more than '
        'one and has said which.'
    ),
}

register_tool(ToolSpec(
    name='budget_status',
    description=(
        "Read what has been budgeted. Give boq_item_code (a BOQI- code) for "
        "the budget items under ONE BOQ line — how many there are, each "
        "item's quantity, rate and cost, and whether they fit the line. Give "
        "budget_id for one budget's items. Give boq_code (a BOQH- code) or "
        "project_code to list the budgets under them.\n\n"
        "A budget covers ONE BOQ line item, and holds budget items. A count of "
        "budgets is not a count of budget items. Every figure returned was "
        "totalled by the system; report them exactly and never add them up "
        "again yourself."
    ),
    summary='Check a budget against its BOQ line',
    service='erp',
    parameters={
        'type': 'object',
        'properties': {
            'boq_item_code': {
                'type': 'string',
                'description': (
                    'One BOQ line, by its code, e.g. BOQI-PB2-0926-0006. '
                    'Returns the budget items under that line.'
                ),
            },
            'budget_id': {
                'type': 'string',
                'description': 'One budget, by the budget_id shown in a budget list.',
            },
            'boq_code': {
                'type': 'string',
                'description': 'List the budgets under this BOQ, e.g. BOQH-2609-0001.',
            },
            'project_code': {
                'type': 'string',
                'description': 'List the budgets under this project.',
            },
            'company': COMPANY_ARG,
        },
        'required': [],
    },
    handler=budget_status,
    requires=(('budget-management', 'view'), ('budget-items', 'view')),
    scope=Scope.COMPANY,
    triggers=('budget', 'budgets', 'budgeted', 'planned', 'cost', 'costing',
              'spend', 'consumption', 'committed'),
    # See the note on `build_budget`: asking about a budget and asking for one
    # to be made share too many words to leave "budget for" on both.
    phrases=('the budget', 'how much is budgeted', 'budget item', 'budget items',
             'budget status', 'within budget', 'over budget'),
))
