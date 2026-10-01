"""Adding one budget item to a BOQ line, as the user states it.

`build_budget` works a budget out: it asks a model to break the BOQ line into
materials and labour, matches each to the catalogue and prices it. That is the
right tool for "budget this line for me" and the wrong one for "add 5,000
picket bricks at 12 taka to this line's budget" -- where the person has
already said the item, the quantity and the rate, and nothing needs working
out. Sent through `build_budget`, that request came back as a demand for the
wall's dimensions, the brick size and the mortar mix.

So this takes the three things a budget line is made of and asks for nothing
else. It writes through the same bulk job `build_budget` does, which is what
creates the line's budget on the way if it has none, and where ERP checks the
row before anything is saved.
"""
import logging
import time
from decimal import Decimal

from agent import links
from agent.interactions import (ON_SCREEN, Fact, Field, Interaction, Kind,
                                Option, Stage, Variant)

from ...registry import Confirm, Scope, ToolSpec, register_tool
from ...results import invalid, ok, proposed, unavailable
from .._erp_http import body, clean, get, money, number, post, quantity, rows
from . import budget_build, budgets
from ._scope import CompanyAmbiguous, CompanyUnavailable, company_problem, resolve_company
from .catalogue import search_items

#: ERP's `boq_item_type` choices, as a person would say them.
logger = logging.getLogger('nexora_ai.agent')

KINDS = (
    ('raw_material', 'Material'),
    ('service', 'Service / labour'),
    ('overhead', 'Overhead'),
)

#: What the tool carries from one card to the next while it asks.
CARRIED = ('item_reference', 'boq_code', 'item', 'quantity', 'rate',
           'item_type', 'company')


def _carried(arguments, **changed):
    kept = {key: arguments.get(key) or '' for key in CARRIED}
    kept.update(changed)
    return kept


def _kind(wanted, item):
    needle = str(wanted or '').strip().lower()
    if 'overhead' in needle:
        return 'overhead'
    if any(word in needle for word in ('service', 'labour', 'labor', 'hire')):
        return 'service'
    if any(word in needle for word in ('material', 'raw', 'stock')):
        return 'raw_material'
    return 'service' if item.get('is_service') else 'raw_material'


def _plain(value):
    """A figure as typed -- ``"1,20,500"`` -- as a Decimal, or ``None``."""
    return number(str(value or '').replace(',', '').strip())


def add_budget_item_preview(arguments, context):
    try:
        company_id = resolve_company(context, arguments.get('company'))
    except (CompanyUnavailable, CompanyAmbiguous) as exc:
        return company_problem(exc)

    reference = (arguments.get('item_reference') or '').strip()
    boq_code = (arguments.get('boq_code') or '').strip()
    if not (reference or boq_code):
        return invalid(
            'No BOQ line was given. Ask which BOQ line the budget item is for '
            '-- its code, its client reference or its name.'
        )

    line, problem, candidates = budget_build._find_line(
        context, company_id, boq_code, reference)
    if problem:
        return problem
    if candidates:
        shown = candidates[:budget_build.CHOICE_LIMIT]
        return proposed(
            'You do not know which BOQ line they mean, and the real list is on '
            'screen for them to tap. Ask which one, in one short sentence. Do '
            'NOT list, name or guess any of them. Nothing has been added.',
            Interaction(
                kind=Kind.CHOICE,
                title='Which BOQ line is this budget item for?',
                summary=f'{len(candidates)} lines match',
                options=tuple(
                    Option(str(row.get('code') or row.get('id')),
                           budget_build._label(row))
                    for row in shown
                ),
                stage=Stage.PREVIEW,
                option_argument='item_reference',
                arguments=_carried(arguments, item_reference=''),
                references=links.references(links.boq_list()),
            ),
        )

    wanted = (arguments.get('item') or '').strip()
    if not wanted:
        return invalid(
            'No item was named. Ask which catalogue item to add to the budget '
            '-- for example the material or the labour -- with its quantity '
            'and rate.'
        )

    found, _truncated = search_items(context, company_id, wanted, limit=15)
    if found is None:
        return unavailable(
            'The Item Catalogue could not be read from ERP, so the item could '
            'not be matched. Tell the user to try again shortly.'
        )
    exact = [row for row in found
             if str(row.get('sku') or '').casefold() == wanted.casefold()
             or str(row.get('name') or '').strip().casefold() == wanted.casefold()]
    pool = exact or found
    if not pool:
        return invalid(
            f'"{wanted}" is not in the Item Catalogue, and a budget item has to '
            f'be a catalogue item.',
            note='Offer to add it to the catalogue with create_catalogue_item, '
                 'then add it to the budget. Do NOT ask the user for '
                 'dimensions, sizes or specifications.',
        )
    if len(pool) > 1:
        return proposed(
            'Nothing has been added. More than one catalogue item matches, and '
            'they are shown on screen to pick from. Ask which one, in one '
            'short sentence. Do NOT name or guess one.',
            Interaction(
                kind=Kind.CHOICE,
                title='Which catalogue item?',
                summary=f'Matching "{wanted}"',
                options=tuple(
                    Option(str(row.get('sku')),
                           f"{clean(row.get('name'))} [{clean(row.get('sku'))}] · "
                           f"{clean(row.get('base_uom'))}")
                    for row in pool[:15] if row.get('sku')
                ),
                stage=Stage.PREVIEW,
                option_argument='item',
                arguments=_carried(arguments,
                                   item_reference=str(line.get('code') or reference)),
            ),
        )
    item = pool[0]

    line_label = budget_build._label(line)
    estimated = number(line.get('estimated_cost'))
    facts = [
        Fact('BOQ line', f"{clean(line.get('code'))} — {line_label}"),
        Fact('Catalogue item', f"{clean(item.get('name'))} [{clean(item.get('sku'))}]"),
        Fact('Unit', clean(item.get('base_uom'))),
    ]
    if estimated is not None:
        facts.append(Fact('BOQ line value', money(estimated)))

    typed_quantity, typed_rate = _plain(arguments.get('quantity')), _plain(arguments.get('rate'))
    if typed_quantity is not None and typed_rate is not None:
        facts.append(Fact('Planned cost', money(typed_quantity * typed_rate),
                          emphasis=True))

    warnings = []
    if not line.get('boq_budgeting_header_pk'):
        warnings.append('This BOQ line has no budget yet. One will be started '
                        'for it when you confirm.')

    # Over the BOQ line's value. Said, not stopped: ERP itself allows a budget
    # above the line, and somebody planning a loss-making item on purpose is
    # entitled to -- but not without being told.
    already = _already_planned(context, company_id, line)
    over = _over_line(estimated, already, typed_quantity, typed_rate)
    if already:
        facts.append(Fact('Already planned on this line', money(already)))
    if over:
        warnings.append(over)

    card = Interaction(
        kind=Kind.FORM,
        title='Add this item to the budget?',
        summary=f"{clean(item.get('name'))} → {line_label}"[:120],
        facts=tuple(facts),
        warnings=tuple(warnings),
        fields=(
            Field('quantity', 'Planned quantity', 'text', required=True,
                  value=(str(arguments.get('quantity') or '').strip() or None)),
            Field('rate', f"Planned rate per {clean(item.get('base_uom'), 'unit')}",
                  'text', required=True,
                  value=(str(arguments.get('rate') or '').strip() or None)),
            Field('item_type', 'Type', 'select', required=True,
                  options=tuple(Option(key, label) for key, label in KINDS),
                  value=_kind(arguments.get('item_type'), item)),
        ),
        options=(Option('add', 'Add to budget', Variant.PRIMARY),),
        references=links.references(links.budget_list()),
        arguments={
            'company_id': company_id,
            'boq_line_id': str(line.get('id')),
            'budget_header_id': str(line.get('boq_budgeting_header_pk') or ''),
            'budget_title': str(line.get('item_name')
                                or line.get('description') or 'Budget')[:120],
            'sku': str(item.get('sku')),
            'unit_code': str(item.get('base_uom') or ''),
            'item_name': clean(item.get('name')),
            'line_code': clean(line.get('code')),
            'line_value': '' if estimated is None else str(estimated),
            'already_planned': str(already),
        },
    )
    return proposed(
        'Nothing has been added. ' + ON_SCREEN + ' Do NOT say the budget item '
        'has been added or saved.',
        card,
    )


def _already_planned(context, company_id, line):
    """What the line's budget already holds, as a Decimal. ``0`` when unknown.

    Best effort: this decides whether a warning is shown, never whether the
    item may be added, so a budget that cannot be read is treated as empty
    rather than as a reason to stop.
    """
    header_id = line.get('boq_budgeting_header_pk')
    if not header_id:
        return Decimal('0')
    try:
        found, _total, _truncated = budgets._read_lines(context, {
            'company_id': company_id,
            'boq_header_line_item_pk': line.get('id'),
            'boq_budgeting_header_id': header_id,
        })
    except Exception:
        logger.warning('Could not read the existing budget of %s', line.get('code'),
                       exc_info=True)
        return Decimal('0')
    total = Decimal('0')
    for row in budgets._latest_version(found or []):
        total += number(row.get('planned_cost')) or Decimal('0')
    return total


def _over_line(line_value, already, planned_quantity, planned_rate):
    """The warning for a budget that exceeds its BOQ line, or ``''``."""
    if line_value is None or planned_quantity is None or planned_rate is None:
        return ''
    cost = planned_quantity * planned_rate
    total = (already or Decimal('0')) + cost
    if total <= line_value:
        return ''
    excess = money(total - line_value)
    if already:
        return (
            f'With this item the budget comes to {money(total)}, which is '
            f'{excess} more than the BOQ line value of {money(line_value)}.'
        )
    return (
        f'This item costs {money(cost)}, which is {excess} more than the BOQ '
        f'line value of {money(line_value)}.'
    )


BULK = '/api/project-management/budgeting-and-estimation/boq-budgeting-line/bulk'

#: How long a click waits for ERP to check one row, and then to save it. Both
#: are sub-second on a healthy worker; the bound is for one that is not, and
#: past it the user is sent to the budget screen to finish there, exactly as
#: before.
CHECK_WAIT = 20
SAVE_WAIT = 25
POLL_EVERY = 0.6

_DONE = ('COMPLETED',)
_STOPPED = ('FAILED', 'CANCELLED', 'PARTIAL')


def _job(context, job_id):
    return body(get(f'{BULK}/{job_id}/status/', context)) or {}


def _wait(context, job_id, until, seconds, sleep):
    """Poll the job until its status is one of ``until`` or it stops. The last
    status payload read, or ``{}`` if it could not be read at all."""
    deadline = time.monotonic() + seconds
    state = {}
    while True:
        try:
            state = _job(context, job_id)
        except Exception:
            logger.warning('Could not read bulk job %s', job_id, exc_info=True)
            return {}
        status = str(state.get('status') or '')
        if status in until or status in _STOPPED or time.monotonic() >= deadline:
            return state
        sleep(POLL_EVERY)


def _row_errors(context, job_id):
    """Why ERP would not take the row, in its own words. ``''`` if unreadable."""
    try:
        found = rows(get(f'{BULK}/{job_id}/rows/', context, {'page_size': 5}),
                     'rows', 'results') or []
    except Exception:
        return ''
    reasons = []
    for row in found:
        reasons.extend(str(reason) for reason in (row.get('errors_list') or []))
        if row.get('commit_error'):
            reasons.append(str(row['commit_error']))
    return '; '.join(dict.fromkeys(reason for reason in reasons if reason))[:400]


def _save_now(context, job_id, sleep=time.sleep):
    """Check the one row, then save it. ``('saved'|'refused'|'pending', reason)``.

    ERP's bulk path is two steps on purpose: rows are checked, and a person
    confirms before anything is written. For a sheet of fifty generated lines
    that second look is the point. For ONE item the user typed and has just
    confirmed on a card, it is the same question asked twice -- so the card's
    confirmation is the go-ahead, and the import is requested as soon as the
    row has passed.

    ``pending`` means ERP did not finish in time or could not be asked. The
    job is still there, and the user is taken to it to finish, as they always
    were.
    """
    state = _wait(context, job_id, ('VALIDATED',), CHECK_WAIT, sleep)
    status = str(state.get('status') or '')
    if status in _STOPPED or (status == 'VALIDATED' and not state.get('valid_rows')):
        return 'refused', _row_errors(context, job_id)
    if status != 'VALIDATED':
        return 'pending', ''

    try:
        # Strict: with one row there is nothing to skip, and a job that
        # "completes" having skipped it would read as saved.
        post(f'{BULK}/{job_id}/commit/', context, {'skip_invalid': False})
    except Exception:
        logger.warning('Could not start the import of bulk job %s', job_id,
                       exc_info=True)
        return 'pending', ''

    state = _wait(context, job_id, _DONE, SAVE_WAIT, sleep)
    status = str(state.get('status') or '')
    if status in _DONE and (state.get('committed_rows') or 0) >= 1:
        return 'saved', ''
    if status in _DONE or status in _STOPPED:
        return 'refused', _row_errors(context, job_id)
    return 'pending', ''


def add_budget_item(arguments, context):
    """Add the one item to the budget. Reached only from a confirmed card."""
    planned_quantity = _plain(arguments.get('quantity'))
    planned_rate = _plain(arguments.get('rate'))
    if planned_quantity is None or planned_quantity <= 0:
        return invalid('The quantity must be a number greater than zero. '
                       'Nothing was added.')
    if planned_rate is None or planned_rate <= 0:
        return invalid('The rate must be a number greater than zero. '
                       'Nothing was added.')
    kind = arguments.get('item_type')
    if kind not in dict(KINDS):
        return invalid('A type must be chosen. Nothing was added.')

    # Three decimals, which is what ERP stores. A figure with more -- a rate
    # worked out by division -- validates as a row and is then refused on
    # commit, so it is rounded here, where it is produced.
    places = Decimal('0.001')
    sent = budget_build.build_budget({
        **arguments,
        'rows': [{
            'boq_item_sku': arguments.get('sku'),
            'boq_item_type': kind,
            'planned_quantity': str(planned_quantity.quantize(places)),
            'unit_code': arguments.get('unit_code') or '',
            'planned_rate': str(planned_rate.quantize(places)),
            'consumption': '0',
        }],
    }, context)

    job_id = (sent.data or {}).get('bulk_job_id') if isinstance(sent.data, dict) else ''
    if not job_id:
        return sent

    outcome, reason = _save_now(context, job_id)
    if outcome == 'pending':
        # Checked but not saved in time: the existing two-step ending.
        return sent

    header_id = sent.data.get('budget_header_id')
    company_id = arguments.get('company_id')
    item = clean(arguments.get('item_name'), 'The item')
    line_code = clean(arguments.get('line_code'), 'the BOQ line')

    if outcome == 'refused':
        return invalid(
            f'ERP did not accept the budget item'
            + (f': {reason}' if reason else '.')
            + ' Nothing was saved.',
            note='Tell the user this reason in plain words. The rows are on '
                 'the budget screen if they want to correct them there.',
            references=links.references(
                links.budget_job(header_id, company_id, job_id), links.budget_list()),
        )

    cost = (planned_quantity * planned_rate).quantize(places)
    over = _over_line(number(arguments.get('line_value')),
                      number(arguments.get('already_planned')),
                      planned_quantity, planned_rate)
    return ok(
        f'{item} was added to the budget of {line_code}: '
        f'{quantity(planned_quantity)} {clean(arguments.get("unit_code"))} at '
        f'{money(planned_rate)} = {money(cost)}. It is saved.'
        + (f' {over}' if over else ''),
        data={'bulk_job_id': str(job_id), 'budget_header_id': str(header_id)},
        references=links.references(
            links.budget(header_id, company_id), links.budget_list()),
    )


COMPANY_ARG = {
    'type': 'string',
    'description': (
        'Which company, by name. Only needed if the user works in more than '
        'one and has said which.'
    ),
}

register_tool(ToolSpec(
    name='add_budget_item',
    description=(
        "Add ONE budget item to a BOQ line's budget: a catalogue item with a "
        "planned quantity and a planned rate. Use this whenever the user asks "
        "to add, insert or put a budget item, material, labour or cost on a "
        "BOQ line. It needs only the BOQ line, the item, the quantity and the "
        "rate — never ask for dimensions, sizes, mix or specifications.\n\n"
        "A budget item is NOT a BOQ item. A BOQ item (or BOQ line) is a line "
        "of work on a BOQ, and a budget item is a cost planned UNDER one. "
        "When the user says 'add a BOQ item', 'add a line to the BOQ' or "
        "names a BOQ (BOQH-...) as the place to add to, use create_boq_item, "
        "not this.\n\n"
        "Call it with whatever of those the user gave; anything missing is "
        "asked for on the card. If the item is not in the Item Catalogue it "
        "says so, and create_catalogue_item adds it. To have the whole budget "
        "worked out from the BOQ line's description instead, use "
        "build_budget. This does NOT add anything on its own — the user "
        "confirms first."
    ),
    summary='Add one budget item to a BOQ line (you confirm first)',
    service='erp',
    parameters={
        'type': 'object',
        'properties': {
            'item_reference': {
                'type': 'string',
                'description': (
                    'Which BOQ line: its code (BOQI-...), its client BOQ '
                    'reference, or its name, as the user said it.'
                ),
            },
            'boq_code': {
                'type': 'string',
                'description': 'The BOQ it is in, e.g. BOQH-2609-0001, if known.',
            },
            'item': {
                'type': 'string',
                'description': (
                    'The catalogue item to budget: its name or SKU, e.g. '
                    '"picket brick".'
                ),
            },
            'quantity': {
                'type': 'string',
                'description': 'Planned quantity, as a plain number, if given.',
            },
            'rate': {
                'type': 'string',
                'description': 'Planned rate per unit, if given. Never estimate one.',
            },
            'item_type': {
                'type': 'string',
                'description': 'material, service or overhead, if the user said.',
            },
            'company': COMPANY_ARG,
        },
        'required': [],
    },
    handler=add_budget_item,
    preview=add_budget_item_preview,
    # The same pair `build_budget` needs: it is the same write.
    requires=(('budget-items', 'bulk-upload-json'), ('budget-items', 'create')),
    scope=Scope.COMPANY,
    mutating=True,
    confirm=Confirm.ALWAYS,
    triggers=('add', 'budget', 'item', 'material', 'labour', 'insert', 'line'),
    phrases=('add a budget item', 'add budget item', 'add to the budget',
             'budget item for', 'add an item to the budget', 'add this to budget'),
))
