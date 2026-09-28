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
"""
from decimal import Decimal

from agent import links

from ...registry import Scope, ToolSpec, register_tool
from ...results import empty, invalid, ok, unavailable
from .._erp_http import (clean, get, money, number, quantity, rows, total_count)
from ._scope import CompanyAmbiguous, CompanyUnavailable, company_problem, resolve_company

HEADERS = ('/api/project-management/budgeting-and-estimation/'
           'boq-budgeting-header/fetch-boq-budgeting-header/')
LINES = ('/api/project-management/budgeting-and-estimation/'
         'boq-budgeting-line/fetch-company-boq-budgeting-line/')

LIST_LIMIT = 12


def budget_status(arguments, context):
    """One budget's lines and whether they fit the BOQ line."""
    try:
        company_id = resolve_company(context, arguments.get('company'))
    except (CompanyUnavailable, CompanyAmbiguous) as exc:
        return company_problem(exc)

    header_id = (arguments.get('budget_id') or '').strip()
    boq_code = (arguments.get('boq_code') or '').strip()
    project_code = (arguments.get('project_code') or '').strip()

    if not (header_id or boq_code or project_code):
        return invalid(
            "Nothing was given to look up. Use boq_summary to find the BOQ "
            "first, then call this with its code."
        )

    if header_id:
        return _one_budget(context, company_id, header_id)
    return _budgets_for(context, company_id, boq_code, project_code)


def _budgets_for(context, company_id, boq_code, project_code):
    params = {'company_id': company_id, 'page_size': 100}
    if project_code:
        params['project_code'] = project_code
    if boq_code:
        params['boq_header_code'] = boq_code

    payload = get(HEADERS, context, params)
    found = rows(payload, 'boq_budgeting_headers', 'headers')
    if found is None:
        return unavailable(
            "ERP returned a budget list this assistant could not read."
        )

    scope = f'BOQ {boq_code}' if boq_code else f'project {project_code}'
    if not found:
        return empty(
            f'There are no budgets under {scope} yet.',
            references=(links.budget_list(),),
        )

    total = total_count(payload, found)
    lines = []
    for row in found[:LIST_LIMIT]:
        versions = row.get('boq_budget_versions') or []
        latest = versions[0] if versions else {}
        lines.append(
            f"- {clean(row.get('title'))}: "
            f"{clean(row.get('status_display'))}"
            + (f", version {clean(latest.get('version_no'))}" if latest else '')
        )
    more = f'\n(and {total - LIST_LIMIT} more)' if total > LIST_LIMIT else ''

    return ok(
        f'{total} budget(s) under {scope}:\n' + '\n'.join(lines) + more,
        note=(
            'Each budget covers ONE BOQ line item. To see what is in one and '
            'whether it fits, call this again with its budget_id.'
        ),
        data=found,
        references=links.references(links.budget_list()),
    )


def _one_budget(context, company_id, header_id):
    payload = get(LINES, context, {
        'company_id': company_id,
        'boq_budgeting_header_id': header_id,
        'page_size': 500,
    })
    found = rows(payload, 'boq_budgeting_lines', 'lines')
    if found is None:
        return unavailable(
            "ERP returned the budget lines in a shape this assistant could not "
            "read."
        )
    if not found:
        return empty(
            'That budget has no lines yet — nothing has been planned against '
            'the BOQ item.',
            references=(links.budget(header_id, company_id),
                        links.budget_list()),
        )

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
        lines.append(
            f"- {clean(row.get('boq_item'))}: "
            f"{quantity(row.get('planned_quantity'))} {clean(row.get('unit'), '')}"
            f" @ {money(row.get('planned_rate'))} = {money(row.get('planned_cost'))}"
        )
    more = f'\n(and {len(found) - LIST_LIMIT} more lines)' if len(found) > LIST_LIMIT else ''

    title = clean((found[0] or {}).get('boq_budgeting_header_title'))
    version = clean((found[0] or {}).get('boq_budgeting_header_version'))

    return ok(
        f'Budget "{title}" (version {version}) has {len(found)} line(s) '
        f'planned at {money(planned)} — {mix}.\n'
        + '\n'.join(lines) + more
        + f'\nCommitted so far {money(committed)}, of which {money(consumed)} '
          f'has actually been issued.',
        note=(
            'Committed already includes what has been issued — do not add them '
            'together.'
        ),
        data=found,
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
        "Read what has been budgeted against a BOQ. Give budget_id for one "
        "budget's lines and totals, or boq_code / project_code to list the "
        "budgets under them.\n\n"
        "Each budget covers ONE BOQ line item, not a whole BOQ. Every figure "
        "returned was totalled by the system; report them exactly and never "
        "add them up again yourself."
    ),
    summary='Check a budget against its BOQ line',
    service='erp',
    parameters={
        'type': 'object',
        'properties': {
            'budget_id': {
                'type': 'string',
                'description': 'One budget, by the id shown in a budget list.',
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
    phrases=('the budget', 'how much is budgeted',
             'budget status', 'within budget', 'over budget'),
))
