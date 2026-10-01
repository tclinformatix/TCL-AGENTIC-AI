"""Reading a BOQ: the header, its lines, and what they come to.

The totals here are the reason this is a tool rather than a page link. A BOQ
line is quantity x rate, a bill is the sum of its lines, and a model asked to
add up forty-six of those will be close -- which is the worst possible outcome
for a figure somebody is about to quote in a meeting. Every number below is
summed in Python from what ERP returned, and `estimated_cost` is preferred over
recomputing it, because ERP validated that it equals quantity x rate when the
line was created.
"""
from decimal import Decimal

from agent import links

from ...registry import Scope, ToolSpec, register_tool
from ...results import empty, invalid, layout, ok, unavailable
from .._erp_http import (body, clean, fetch_all, get, money, number,
                         quantity, rows, total_count)
from ._find import ProjectProblem, resolve_project
from ._scope import CompanyAmbiguous, CompanyUnavailable, company_problem, resolve_company

HEADERS = '/api/project-management/boq-management/boq-header/fetch-boq-header/'
LINES = ('/api/project-management/boq-management/boq-header-line-items/'
         'fetch-boq-header-line-items/')
COMPANY_LINES = ('/api/project-management/boq-management/boq-header-line-items/'
                 'fetch-company-boq-header-line-items/')

#: Rows written out in full. A BOQ is the thing people ask to see "all items"
#: of, so this is generous; past it the text says how many were left out
#: rather than implying the list is complete.
LIST_LIMIT = 60


def _header_of_line(context, company_id, line_code):
    """The BOQ a line belongs to, by the line's code. Its code, or ``''``.

    ``BOQI-PB2-0926-0006`` is a line and ``BOQH-2609-0005`` is the BOQ it sits
    on. They differ by one letter, so a user reading a line code off a card and
    asking to "list the BOQ items" hands over the wrong one -- and until this,
    that request reached ERP as a BOQ code, matched nothing, and came back as a
    500 the user was shown as "Nexora is not responding right now".
    """
    try:
        payload = get(COMPANY_LINES, context, {
            'company_id': company_id, 'search': line_code, 'page_size': 5,
        })
    except Exception:
        return ''
    found = rows(payload, 'boq_header_line_items') or []
    for row in found:
        if str(row.get('code') or '').strip().casefold() == line_code.casefold():
            return str(row.get('boq_header_code') or '')
    return ''


def boq_summary(arguments, context):
    """One BOQ's lines and their total, or the BOQs under a project."""
    try:
        company_id = resolve_company(context, arguments.get('company'))
    except (CompanyUnavailable, CompanyAmbiguous) as exc:
        return company_problem(exc)

    code = (arguments.get('boq_code') or '').strip()
    project = (arguments.get('project') or '').strip()

    if not code:
        if not project:
            return invalid(
                "Neither a BOQ nor a project was given.",
                note='Ask the user which BOQ or which project they mean.',
            )
        try:
            project_code = resolve_project(context, company_id, project)
        except ProjectProblem as exc:
            return invalid(exc.message, note=exc.note)
        return _boqs_under_project(context, company_id, project_code)

    if code.upper().startswith('BOQI-'):
        header_code = _header_of_line(context, company_id, code)
        if not header_code:
            return invalid(
                f'{code} is a BOQ line, and no line with that code was found.',
                note='Ask the user which BOQ they mean.',
            )
        code = header_code

    return _one_boq(context, company_id, code)


def _boqs_under_project(context, company_id, project_code):
    payload = get(HEADERS, context, {
        'company_id': company_id, 'project_code': project_code, 'page_size': 50,
    })
    found = rows(payload, 'boq_headers')
    if found is None:
        return unavailable(
            "ERP returned a BOQ list this assistant could not read."
        )
    if not found:
        return empty(
            f'Project {project_code} has no BOQs yet.',
            references=(links.boq_list(),),
        )

    total = total_count(payload, found)
    lines = [
        f"- {clean(row.get('code'))}: {clean(row.get('title'))}, "
        f"work {clean(row.get('project_work_name'))}, "
        f"{clean(row.get('status_display') or row.get('status'))}"
        for row in found[:LIST_LIMIT]
    ]
    more = f'\n(and {total - LIST_LIMIT} more)' if total > LIST_LIMIT else ''

    chips = ()
    if len(found) <= 3:
        chips = links.references(*[
            links.boq(row.get('id'), company_id, label=clean(row.get('code')))
            for row in found
        ])

    return ok(
        f'{total} BOQ(s) under project {project_code}:\n'
        + '\n'.join(lines) + more,
        data=found,
        display=layout(
            title=f'BOQs under project {project_code}',
            facts=[('BOQs', total)],
            columns=('Code', 'Title', 'Work', 'Status'),
            rows=[
                [clean(row.get('code')), clean(row.get('title')),
                 clean(row.get('project_work_name')),
                 clean(row.get('status_display') or row.get('status'))]
                for row in found
            ],
            total=total,
        ),
        references=links.references(*chips, links.boq_list()),
    )


def _one_boq(context, company_id, code):
    found, total, truncated = fetch_all(
        LINES, context, {'company_id': company_id, 'boq_header_code': code},
        'boq_header_line_items', 'line_items', fetch=get,
    )
    if found is None:
        return unavailable(
            f"ERP returned the lines of BOQ {code} in a shape this assistant "
            f"could not read."
        )
    if not found:
        return empty(
            f'BOQ {code} has no line items yet.',
            references=(links.boq_list(),),
        )

    # Totalled here, in Decimal, from the figures ERP validated. Not by the
    # model, and not in float: see `_erp_http.number`.
    total_value = Decimal('0')
    priced = 0
    unpriced = 0
    header_id = None
    for row in found:
        header_id = header_id or row.get('boq_header_pk') or row.get('boq_header')
        amount = number(row.get('estimated_cost'))
        if amount is None:
            qty, rate = number(row.get('quantity')), number(row.get('rate'))
            amount = qty * rate if (qty is not None and rate is not None) else None
        if amount is None:
            unpriced += 1
        else:
            total_value += amount
            priced += 1

    lines = []
    for row in found[:LIST_LIMIT]:
        label = clean(row.get('item_name') or row.get('description'))[:60]
        reference = row.get('reference_to_client_BOQ')
        prefix = f"{clean(reference)} " if reference else ''
        code_part = f" [{clean(row.get('code'))}]" if row.get('code') else ''
        lines.append(
            f"- {prefix}{label}{code_part}: "
            f"{quantity(row.get('quantity'))} {clean(row.get('unit_symbol'), '')}"
            f" @ {money(row.get('rate'))} = {money(row.get('estimated_cost'))}"
        )
    more = ''
    if len(found) > LIST_LIMIT:
        more = (f'\n(showing {LIST_LIMIT} of {len(found)} lines; '
                f'{len(found) - LIST_LIMIT} more are not listed here)')
    if truncated:
        # The total below would be short, and a short total that looks whole is
        # the failure this module exists to prevent.
        more += (f'\nOnly {len(found)} of {total} lines could be read, so the '
                 f'total covers those lines only.')

    # Stated rather than left for the reader to infer from a short total. A BOQ
    # arriving without rates is a normal thing -- the client has not priced it
    # yet -- and the next question is "what do we charge", not "why is the
    # total wrong".
    gap = ''
    if unpriced:
        gap = (f'\n{unpriced} of those line(s) have no rate, so they are not in '
               f'the total.')

    return ok(
        f'BOQ {code} has {len(found)} line item(s) totalling '
        f'{money(total_value)} across {priced} priced line(s).\n'
        + '\n'.join(lines) + more + gap,
        data=found,
        display=layout(
            title=f'BOQ {code}',
            facts=[('Line items', len(found)), ('Total', money(total_value)),
                   ('Without a rate', unpriced or '')],
            columns=('Ref', 'Item', 'Qty', 'Unit', 'Rate', 'Amount'),
            align=('left', 'left', 'right', 'left', 'right', 'right'),
            rows=[
                [clean(row.get('reference_to_client_BOQ') or row.get('code')),
                 clean(row.get('item_name') or row.get('description'))[:80],
                 quantity(row.get('quantity')), clean(row.get('unit_symbol'), ''),
                 money(row.get('rate')), money(row.get('estimated_cost'))]
                for row in found
            ],
            notes=[(f'Only {len(found)} of {total} lines could be read, so the '
                    f'total covers those lines only.') if truncated else ''],
        ),
        references=links.references(
            links.boq(header_id, company_id), links.boq_list(),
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
    name='boq_summary',
    description=(
        "Read a Bill of Quantities: its line items, their rates and what they "
        "total. Give boq_code for one BOQ, or project to list the BOQs "
        "under a project.\n\n"
        "Every total this returns was added up by the system, not estimated. "
        "Report the figures exactly as given and never recalculate them "
        "yourself."
    ),
    summary='Read a BOQ and its total value',
    service='erp',
    parameters={
        'type': 'object',
        'properties': {
            'boq_code': {
                'type': 'string',
                'description': 'The BOQ code, e.g. BOQH-2609-0001.',
            },
            'project': {
                'type': 'string',
                'description': (
                    'List the BOQs under this project instead. Use when the '
                    'user named a project rather than a BOQ — its name, short '
                    'name or code, in their words.'
                ),
            },
            'company': COMPANY_ARG,
        },
        'required': [],
    },
    handler=boq_summary,
    requires=(('boq-management', 'view'), ('boq-items', 'view')),
    scope=Scope.COMPANY,
    triggers=('boq', 'bill', 'quantity', 'quantities', 'lines', 'items',
              'estimate', 'tender'),
    phrases=('bill of quantity', 'bill of quantities', 'the boq',
             'boq total', 'boq lines', 'boq items', 'what is in the boq'),
))
