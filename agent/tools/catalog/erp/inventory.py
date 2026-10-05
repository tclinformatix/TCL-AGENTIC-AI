"""Inventory and requisition records: how many there are, what they are, and
raising a material issue.

**Why these exist.** Three answers were wrong, all for the same reason --
there was no tool for the question, so the model answered it with the nearest
tool that existed:

* "how many items does the company have" went to `search_catalogue_items`,
  which reports one search page (capped at 40, active items only) and so could
  never be the Items page total;
* "how many stock transfer entries are in the list" went to the analytics
  datasets, which count stock *movements* or the caller's own work queue --
  real numbers, answering a different question;
* "how much stock is in the JS.R warehouse" had no warehouse to narrow by.

**The rule here: the number is the page's number.** Each list tool calls the
same endpoint, with the same filters, that the matching screen calls, and
reads the total from the same field the screen's table does
(`useFetchList.js`: `count`, else `pagination.total_count`). Asked with no
filters, the answer is the total in that page's header.

**Filters are checked before they are sent.** ERP ignores a filter it does not
recognise and returns the whole company -- so a status that is not one ERP
knows is refused here, by name, rather than silently widening the answer.
Warehouse and project names are resolved to ERP's ids in Python
(`._warehouse`, `._find`); the model never supplies an id.

**Creating a material issue** follows `create.py`: a card built from ERP's own
lists, and only a click reaches ERP. It creates a **DRAFT** -- the same thing
the screen's Create button makes. Submitting it reserves stock and starts the
approval that, once signed, takes the stock out and posts to the ledger; that
step stays on the screen, where the lines and the cost centre are checked.
"""
import logging
import re
from datetime import date

from agent import links
from agent.interactions import (ON_SCREEN, Fact, Field, Interaction, Kind,
                                Option, Stage, Variant)

from ...registry import Confirm, Scope, ToolSpec, register_tool
from ...results import empty, invalid, layout, ok, proposed, unavailable
from .._erp_http import body, clean, fetch_all, get, money, number, post, rows, total_count
from .._http import resolve_date
from ._find import ProjectProblem, resolve_project
from ._scope import CompanyAmbiguous, CompanyUnavailable, company_problem, resolve_company
from ._warehouse import (WarehouseProblem, label as warehouse_label, match_warehouse,
                         resolve_warehouse, warehouse_problem)
from .catalogue import search_items

logger = logging.getLogger('nexora_ai.agent')

ITEMS = '/api/inventory-management/item/fetch-items/'
STOCK_BALANCE = '/api/inventory-management/stock/balance/fetch/'
TRANSFERS = '/api/inventory-management/transfer/stock-transfer/fetch/'
ISSUES = '/api/inventory-management/issue/material-issue/fetch/'
ISSUE_UTILS = '/api/inventory-management/issue/material-issue/utils/'
CREATE_ISSUE = '/api/inventory-management/issue/material-issue/create/'
CREATE_ISSUE_FROM_REQUISITION = (
    '/api/inventory-management/issue/material-issue/create-from-requisition/')
REQUISITIONS = '/api/requisition-management/requisitions/fetch-requisitions/'

#: Rows shown with a count. The total is ERP's, whatever this is.
SHOWN = 20

#: Projects offered on a card before it stops being a choice and becomes a list.
PROJECT_CHOICES = 15

#: Lines one chat message can reasonably carry. More belong on the screen.
LINE_LIMIT = 20

#: What a person says -> the status ERP stores. Stock transfers and material
#: issues share one lifecycle (`StockTransferStatus`, `MaterialIssueStatus`).
DOCUMENT_STATUS = {
    'draft': 'DRAFT',
    'pending': 'PENDING_APPROVAL', 'pending approval': 'PENDING_APPROVAL',
    'pending_approval': 'PENDING_APPROVAL', 'submitted': 'PENDING_APPROVAL',
    'awaiting approval': 'PENDING_APPROVAL',
    'approved': 'APPROVED', 'completed': 'APPROVED', 'posted': 'APPROVED',
    'rejected': 'REJECTED',
    'reversed': 'REVERSED',
}

#: `Requisition.REQUISITION_STATUS`. ERP spells received ``RECIEVED``.
REQUISITION_STATUS = {
    'draft': 'DRAFT',
    'submitted': 'SUBMITTED', 'pending': 'SUBMITTED',
    'pending approval': 'SUBMITTED', 'awaiting approval': 'SUBMITTED',
    'approved': 'APPROVED',
    'rejected': 'REJECTED',
    'received': 'RECIEVED', 'recieved': 'RECIEVED',
}

#: `Requisition.PRIORITY_CHOICES`.
PRIORITY = {'low': 'LOW', 'medium': 'MEDIUM', 'normal': 'MEDIUM',
            'high': 'HIGH', 'urgent': 'URGENT'}

#: Item type -> the `fetch-items` flag that narrows to it.
ITEM_TYPE = {
    'stock': 'is_stock_item', 'stock item': 'is_stock_item',
    'material': 'is_stock_item', 'materials': 'is_stock_item',
    'service': 'is_service', 'services': 'is_service',
    'tool': 'is_tool', 'tools': 'is_tool',
    'producible': 'is_producible', 'produced': 'is_producible',
}

_SPACES = re.compile(r'[\s_\-]+')


class _Problem(Exception):
    """A filter that cannot be sent. Carries the result to return instead."""

    def __init__(self, result):
        super().__init__(result.text)
        self.result = result


def _key(text):
    return _SPACES.sub(' ', str(text or '').strip().lower())


def _statuses(wanted, table, kind):
    """``'pending, approved'`` -> ``['PENDING_APPROVAL', 'APPROVED']``, or raise."""
    if not str(wanted or '').strip():
        return []
    known = set(table.values())
    found = []
    for piece in str(wanted).split(','):
        text = piece.strip()
        if not text:
            continue
        status = table.get(_key(text)) or (text.upper() if text.upper() in known else None)
        if status is None:
            choices = ', '.join(sorted({k for k in table if ' ' not in k and '_' not in k}))
            raise _Problem(invalid(
                f'"{text}" is not a {kind} status. Nothing was looked up.',
                note=f'The statuses are: {choices}. Ask the user which one they '
                     f'mean, or leave the status out to count all of them.',
            ))
        if status not in found:
            found.append(status)
    return found


def _date(value, name):
    if not str(value or '').strip():
        return None
    resolved, problem = resolve_date(value)
    if problem:
        raise _Problem(invalid(f'The {name} date could not be read. {problem}'))
    return resolved


def _company(arguments, context):
    try:
        return resolve_company(context, arguments.get('company'))
    except (CompanyUnavailable, CompanyAmbiguous) as exc:
        raise _Problem(company_problem(exc))


def _warehouse(context, company_id, wanted):
    try:
        return resolve_warehouse(context, company_id, wanted)
    except WarehouseProblem as exc:
        raise _Problem(warehouse_problem(exc))


def _project(context, company_id, wanted):
    try:
        return resolve_project(context, company_id, wanted)
    except ProjectProblem as exc:
        raise _Problem(invalid(exc.message, note=exc.note))


def _first_page(path, context, params):
    """``(rows, total, payload)`` for the first ``SHOWN`` rows, or ``None``."""
    try:
        payload = get(path, context, {**params, 'page_size': SHOWN})
    except Exception:
        logger.info('ERP list %s failed', path, exc_info=True)
        return None
    found = rows(payload)
    if found is None:
        return None
    return found, total_count(payload, found), payload


def _counted(total, shown, noun):
    if total == 1:
        return f'There is 1 {noun}'
    if total > shown:
        return f'There are {total} {noun}s in total; the {shown} most recent are listed'
    return f'There are {total} {noun}s'


def _filters_said(said):
    said = [part for part in said if part]
    return f" ({'; '.join(said)})" if said else ''


def _guarded(handler):
    """Turn a :class:`_Problem` raised anywhere in a handler into its result."""
    def run(arguments, context):
        try:
            return handler(arguments, context)
        except _Problem as problem:
            return problem.result
    run.__name__ = handler.__name__
    run.__doc__ = handler.__doc__
    return run


# ---------------------------------------------------------------------------
# Items
# ---------------------------------------------------------------------------

@_guarded
def list_items(arguments, context):
    """The Item Catalogue's size, as the Items page counts it."""
    company_id = _company(arguments, context)
    params = {'company_id': company_id}
    said = []

    search = (arguments.get('search') or '').strip()
    if search:
        params['search'] = search
        said.append(f'matching "{search}"')

    item_type = _key(arguments.get('item_type'))
    if item_type:
        flag = ITEM_TYPE.get(item_type)
        if flag is None:
            return invalid(
                f'"{arguments.get("item_type")}" is not an item type. Nothing '
                f'was looked up.',
                note='The types are: stock item, service, tool, producible. '
                     'Leave it out to count every item.',
            )
        params[flag] = 'true'
        said.append(item_type)

    active = _key(arguments.get('active'))
    if active in ('true', 'yes', 'active'):
        params['is_active'] = 'true'
        said.append('active only')
    elif active in ('false', 'no', 'inactive'):
        params['is_active'] = 'false'
        said.append('inactive only')

    page = _first_page(ITEMS, context, params)
    if page is None:
        return unavailable('The Item list could not be read from ERP. Tell the '
                           'user to try again shortly.')
    found, total, _payload = page
    where = _filters_said(said)
    if not total:
        return empty(f'No items{where} in the Item Catalogue.')

    text = (f'{_counted(total, len(found), "item")}{where}. This is the same '
            f'total the Items page shows.\n')
    text += '\n'.join(
        f"- {clean(r.get('name'))} [{clean(r.get('sku'))}] · "
        f"{clean(r.get('category_name'))} › {clean(r.get('sub_category_name'))} · "
        f"{clean(r.get('base_uom_symbol'))}"
        + ('' if r.get('is_active', True) else ' · inactive')
        for r in found
    )
    return ok(
        text,
        data={'total': total, 'items': found},
        note='Give the total exactly as stated. Do NOT add the listed rows up '
             'yourself.',
        display=layout(
            title='Items' + where,
            facts=[('Total items', str(total))],
            columns=('Item', 'SKU', 'Category', 'Unit'),
            rows=[[clean(r.get('name')), clean(r.get('sku')),
                   clean(r.get('category_name')), clean(r.get('base_uom_symbol'))]
                  for r in found],
            notes=[f'Showing {len(found)} of {total}.'] if total > len(found) else (),
        ),
        references=links.references(links.items()),
    )


# ---------------------------------------------------------------------------
# Stock in a warehouse
# ---------------------------------------------------------------------------

@_guarded
def list_stock_balance(arguments, context):
    """What is actually on the shelves, per item, as Stock Management shows it."""
    company_id = _company(arguments, context)
    params = {'company_id': company_id, 'has_stock': 'true'}
    said = []

    warehouse = None
    if (arguments.get('warehouse') or '').strip():
        warehouse = _warehouse(context, company_id, arguments.get('warehouse'))
        params['warehouse'] = warehouse['id']
        said.append(f'in {warehouse_label(warehouse)}')

    search = (arguments.get('item') or '').strip()
    if search:
        params['search'] = search
        said.append(f'items matching "{search}"')

    try:
        found, total, truncated = fetch_all(STOCK_BALANCE, context, params, fetch=get)
    except Exception:
        logger.info('Stock balance read failed', exc_info=True)
        found, total, truncated = None, 0, False
    if found is None:
        return unavailable('Stock balances could not be read from ERP. Tell the '
                           'user to try again shortly.')
    where = _filters_said(said)
    if not found:
        return empty(f'No stock on hand{where}.')

    # One row per (item, warehouse, bin, batch, status) bucket; a person asking
    # what is in a warehouse means per item, so the buckets are added up here.
    per_item = {}
    value = 0
    for row in found:
        key = (clean(row.get('item_sku')), clean(row.get('item_name')))
        entry = per_item.setdefault(key, {'quantity': 0, 'value': 0, 'atp': 0})
        entry['quantity'] += number(row.get('quantity')) or 0
        entry['atp'] += number(row.get('available_to_promise')) or 0
        entry['value'] += number(row.get('total_value')) or 0
        value += number(row.get('total_value')) or 0

    ranked = sorted(per_item.items(), key=lambda kv: kv[1]['value'], reverse=True)
    text = (f'Stock on hand{where}: {money(value)} across {len(per_item)} item(s) '
            f'and {len(found)} stock line(s).')
    if truncated:
        text += (f' Only the first {len(found)} of {total} stock lines could be '
                 f'read, so these totals are a lower bound.')
    text += '\nLargest by value:\n' + '\n'.join(
        f'- {name} [{sku}]: qty {entry["quantity"]:,}, available '
        f'{entry["atp"]:,}, value {money(entry["value"])}'
        for (sku, name), entry in ranked[:SHOWN]
    )
    if len(ranked) > SHOWN:
        text += f'\n...and {len(ranked) - SHOWN} more item(s).'

    note = 'Give the totals exactly as stated. Do NOT add rows up yourself.'
    if warehouse:
        note += (f' These figures are for the {warehouse_label(warehouse)} '
                 f'warehouse only.')
    return ok(
        text,
        data={'value': str(value), 'items': len(per_item), 'lines': len(found),
              'warehouse': warehouse, 'truncated': truncated},
        note=note,
        display=layout(
            title='Stock on hand' + where,
            facts=[('Value', money(value)), ('Items', str(len(per_item))),
                   ('Stock lines', str(len(found)))],
            columns=('Item', 'SKU', 'Quantity', 'Available', 'Value'),
            align=('', '', 'right', 'right', 'right'),
            rows=[[name, sku, f'{e["quantity"]:,}', f'{e["atp"]:,}', money(e['value'])]
                  for (sku, name), e in ranked[:SHOWN]],
        ),
        references=links.references(links.stock_management()),
    )


# ---------------------------------------------------------------------------
# Stock transfers and material issues
# ---------------------------------------------------------------------------

def _document_filters(arguments, context, company_id, warehouse_params):
    """The filters a transfer or issue list shares. ``(params, said)``."""
    params, said = {}, []
    statuses = _statuses(arguments.get('status'), DOCUMENT_STATUS, 'document')
    if len(statuses) > 1:
        # These two lists filter on one exact status; a comma list would match
        # nothing at all and read as "there are none".
        raise _Problem(invalid(
            'Only one status can be counted at a time here. Nothing was looked up.',
            note='Ask which status, or count each one with its own call.',
        ))
    if statuses:
        params['status'] = statuses[0]
        said.append(statuses[0].replace('_', ' ').lower())

    for argument, param, words in warehouse_params:
        if (arguments.get(argument) or '').strip():
            warehouse = _warehouse(context, company_id, arguments.get(argument))
            params[param] = warehouse['id']
            said.append(f'{words} {warehouse_label(warehouse)}')

    date_from = _date(arguments.get('date_from'), 'from')
    date_to = _date(arguments.get('date_to'), 'to')
    if date_from:
        params['date_from'] = date_from
    if date_to:
        params['date_to'] = date_to
    if date_from or date_to:
        said.append(f"dated {date_from or '…'} to {date_to or '…'}")

    search = (arguments.get('search') or '').strip()
    if search:
        params['search'] = search
        said.append(f'matching "{search}"')
    return params, said


@_guarded
def list_stock_transfers(arguments, context):
    """How many stock transfers there are, as the Stock Transfer list counts them."""
    company_id = _company(arguments, context)
    filters, said = _document_filters(arguments, context, company_id, (
        ('from_warehouse', 'source_warehouse', 'from'),
        ('to_warehouse', 'destination_warehouse', 'to'),
    ))
    page = _first_page(TRANSFERS, context, {'company_id': company_id, **filters})
    if page is None:
        return unavailable('The stock transfer list could not be read from ERP. '
                           'Tell the user to try again shortly.')
    found, total, _payload = page
    where = _filters_said(said)
    if not total:
        return empty(f'No stock transfers{where}.',
                     references=links.references(links.stock_transfers()))

    text = (f'{_counted(total, len(found), "stock transfer")}{where}. This is '
            f'the same total the Stock Transfer list shows.\n')
    text += '\n'.join(
        f"- {clean(r.get('transfer_no'))} · {clean(r.get('transfer_date'))} · "
        f"{clean(r.get('source_warehouse_name'))} → "
        f"{clean(r.get('destination_warehouse_name'))} · "
        f"{clean(r.get('status_display') or r.get('status'))} · "
        f"{money(r.get('transfer_value_base'))}"
        for r in found
    )
    return ok(
        text,
        data={'total': total, 'transfers': found},
        note='Give the total exactly as stated. Do NOT count the listed rows '
             'yourself.',
        display=layout(
            title='Stock transfers' + where,
            facts=[('Total transfers', str(total))],
            columns=('Transfer', 'Date', 'From', 'To', 'Status', 'Value'),
            align=('', '', '', '', '', 'right'),
            rows=[[clean(r.get('transfer_no')), clean(r.get('transfer_date')),
                   clean(r.get('source_warehouse_name')),
                   clean(r.get('destination_warehouse_name')),
                   clean(r.get('status_display') or r.get('status')),
                   money(r.get('transfer_value_base'))] for r in found],
            notes=[f'Showing {len(found)} of {total}.'] if total > len(found) else (),
        ),
        references=links.references(links.stock_transfers()),
    )


@_guarded
def list_material_issues(arguments, context):
    """How many material issues there are, as the Material Issue list counts them."""
    company_id = _company(arguments, context)
    filters, said = _document_filters(arguments, context, company_id, (
        ('warehouse', 'warehouse', 'from'),
    ))
    if (arguments.get('project') or '').strip():
        code = _project(context, company_id, arguments.get('project'))
        filters['project'] = code
        said.append(f'project {code}')

    page = _first_page(ISSUES, context, {'company_id': company_id, **filters})
    if page is None:
        return unavailable('The material issue list could not be read from ERP. '
                           'Tell the user to try again shortly.')
    found, total, _payload = page
    where = _filters_said(said)
    if not total:
        return empty(f'No material issues{where}.',
                     references=links.references(links.material_issues()))

    text = (f'{_counted(total, len(found), "material issue")}{where}. This is '
            f'the same total the Material Issue list shows.\n')
    text += '\n'.join(
        f"- {clean(r.get('issue_no'))} · {clean(r.get('issue_date'))} · "
        f"{clean(r.get('warehouse_name'))} · {clean(r.get('project_name'))} · "
        f"{clean(r.get('status_display') or r.get('status'))} · "
        f"{money(r.get('issue_value_base'))}"
        for r in found
    )
    return ok(
        text,
        data={'total': total, 'issues': found},
        note='Give the total exactly as stated. Do NOT count the listed rows '
             'yourself.',
        display=layout(
            title='Material issues' + where,
            facts=[('Total issues', str(total))],
            columns=('Issue', 'Date', 'Warehouse', 'Project', 'Status', 'Value'),
            align=('', '', '', '', '', 'right'),
            rows=[[clean(r.get('issue_no')), clean(r.get('issue_date')),
                   clean(r.get('warehouse_name')), clean(r.get('project_name')),
                   clean(r.get('status_display') or r.get('status')),
                   money(r.get('issue_value_base'))] for r in found],
            notes=[f'Showing {len(found)} of {total}.'] if total > len(found) else (),
        ),
        references=links.references(links.material_issues()),
    )


# ---------------------------------------------------------------------------
# Requisitions
# ---------------------------------------------------------------------------

@_guarded
def list_requisitions(arguments, context):
    """How many requisitions there are, as the Requisition list counts them.

    ERP scopes this list to the caller's own company and locations and takes
    no `company_id` -- so none is sent, and a company named by the user is
    used only to find a project in it.
    """
    params, said = {}, []

    statuses = _statuses(arguments.get('status'), REQUISITION_STATUS, 'requisition')
    if statuses:
        params['status'] = ','.join(statuses)
        said.append(' or '.join(s.lower() for s in statuses))
    priorities = _statuses(arguments.get('priority'), PRIORITY, 'priority')
    if priorities:
        params['priority'] = ','.join(priorities)
        said.append(f"{' or '.join(p.lower() for p in priorities)} priority")

    company_id = None
    if (arguments.get('project') or '').strip():
        company_id = _company(arguments, context)
        code = _project(context, company_id, arguments.get('project'))
        params['project'] = code
        said.append(f'project {code}')

    for argument, param, words in (('from_warehouse', 'from_store', 'from'),
                                   ('to_warehouse', 'to_store', 'to')):
        if (arguments.get(argument) or '').strip():
            company_id = company_id or _company(arguments, context)
            warehouse = _warehouse(context, company_id, arguments.get(argument))
            params[param] = warehouse['id']
            said.append(f'{words} {warehouse_label(warehouse)}')

    date_from = _date(arguments.get('date_from'), 'from')
    date_to = _date(arguments.get('date_to'), 'to')
    if date_from:
        params['date_from'] = date_from
    if date_to:
        params['date_to'] = date_to
    if date_from or date_to:
        said.append(f"raised {date_from or '…'} to {date_to or '…'}")

    search = (arguments.get('search') or '').strip()
    if search:
        params['search'] = search
        said.append(f'matching "{search}"')

    page = _first_page(REQUISITIONS, context, params)
    if page is None:
        return unavailable('The requisition list could not be read from ERP. '
                           'Tell the user to try again shortly.')
    found, total, payload = page
    where = _filters_said(said)
    if not total:
        return empty(f'No requisitions{where}.',
                     references=links.references(links.requisitions()))

    stats = payload.get('statistics') if isinstance(payload, dict) else None
    breakdown = ''
    if isinstance(stats, dict):
        by_status = [
            f"{clean(entry.get('label'))} {entry.get('count')}"
            for entry in (stats.get('status_breakdown') or {}).values()
            if isinstance(entry, dict) and entry.get('count')
        ]
        if by_status:
            breakdown = f" By status: {', '.join(by_status)}."
        if stats.get('total_amount'):
            breakdown += f" Total value {money(stats.get('total_amount'))}."

    text = (f'{_counted(total, len(found), "requisition")}{where}.{breakdown} '
            f'This is the same total the Requisition list shows.\n')
    text += '\n'.join(
        f"- {clean(r.get('requisition_no'))} · {clean(r.get('project_name'))} · "
        f"{clean(r.get('status_display') or r.get('requisition_status'))} · "
        f"{clean(r.get('priority_display') or r.get('priority'))}"
        for r in found
    )
    return ok(
        text,
        data={'total': total, 'statistics': stats, 'requisitions': found},
        note='Give the total and the status counts exactly as stated. Do NOT '
             'count the listed rows yourself.',
        display=layout(
            title='Requisitions' + where,
            facts=[('Total requisitions', str(total))],
            columns=('Requisition', 'Project', 'Status', 'Priority'),
            rows=[[clean(r.get('requisition_no')), clean(r.get('project_name')),
                   clean(r.get('status_display') or r.get('requisition_status')),
                   clean(r.get('priority_display') or r.get('priority'))]
                  for r in found],
            notes=[f'Showing {len(found)} of {total}.'] if total > len(found) else (),
        ),
        references=links.references(links.requisitions()),
    )


# ---------------------------------------------------------------------------
# Create a material issue
# ---------------------------------------------------------------------------

def _issue_utils(context, company_id, project_code=None):
    params = {'company_id': company_id}
    if project_code:
        params['project_code'] = project_code
    try:
        payload = get(ISSUE_UTILS, context, params)
    except Exception:
        logger.warning('Material issue utils failed', exc_info=True)
        return None
    return payload if isinstance(payload, dict) else None


def _lines(context, company_id, wanted):
    """The model's ``[{item, quantity}]`` as ERP lines, plus what to show.

    Returns ``(lines, facts)``; raises :class:`_Problem` on anything that would
    otherwise be guessed -- an item matching two catalogue entries, a quantity
    that is not a positive number.
    """
    if not wanted:
        return [], []
    if not isinstance(wanted, list):
        wanted = [wanted]
    if len(wanted) > LINE_LIMIT:
        raise _Problem(invalid(
            f'{len(wanted)} lines is more than a chat card should carry.',
            note=f'Suggest creating the issue with up to {LINE_LIMIT} lines here '
                 f'and adding the rest on the Material Issue screen, or using '
                 f'its bulk upload.',
        ))

    lines, facts = [], []
    for number_, line in enumerate(wanted, start=1):
        if not isinstance(line, dict):
            raise _Problem(invalid(
                f'Line {number_} is not an item and a quantity. Nothing was set up.',
                note='Call again with lines as [{"item": "...", "quantity": n}].',
            ))
        term = clean(line.get('item'), '').strip()
        quantity = number(line.get('quantity'))
        if not term:
            raise _Problem(invalid(f'Line {number_} names no item. Ask which item.'))
        if quantity is None or quantity <= 0:
            raise _Problem(invalid(
                f'Line {number_} ({term}) has no quantity above zero. Ask how '
                f'many to issue.'))

        found, _truncated = search_items(context, company_id, term, limit=10)
        if found is None:
            raise _Problem(unavailable('The Item Catalogue could not be read from '
                                       'ERP. Tell the user to try again shortly.'))
        exact = [r for r in found
                 if clean(r.get('sku'), '').casefold() == term.casefold()
                 or _key(r.get('name')) == _key(term)]
        pool = exact or found
        if not pool:
            raise _Problem(invalid(
                f'No active catalogue item matches "{term}". Nothing was set up.',
                note='Tell the user exactly that and ask for the item name or SKU.',
            ))
        if len(pool) > 1:
            named = '; '.join(f"{clean(r.get('name'))} [{clean(r.get('sku'))}]"
                              for r in pool[:6])
            raise _Problem(invalid(
                f'"{term}" matches {len(pool)} catalogue items. Nothing was set up.',
                note=f'Ask which one they mean: {named}. Do NOT pick one yourself.',
            ))
        item = pool[0]
        if item.get('is_service'):
            raise _Problem(invalid(
                f"{clean(item.get('name'))} is a service, and services are not "
                f"held in stock, so they cannot be issued from a warehouse."))
        lines.append({'item_id': str(item.get('id')), 'quantity': str(quantity)})
        facts.append(Fact(
            f'Line {number_}',
            f"{clean(item.get('name'))} [{clean(item.get('sku'))}] × "
            f"{quantity:,} {clean(item.get('base_uom'), '')}".strip(),
        ))
    return lines, facts


def _carried(arguments):
    """What the next card in the flow needs, from what the user has said so far."""
    keep = ('company', 'warehouse', 'cost_center', 'issue_date', 'purpose', 'lines')
    return {key: arguments[key] for key in keep if arguments.get(key)}


@_guarded
def create_material_issue_preview(arguments, context):
    company_id = _company(arguments, context)

    # From an approved requisition: ERP copies the lines, the warehouse and
    # the project across, so the card is only the date and the purpose.
    requisition_no = (arguments.get('requisition') or '').strip()
    if requisition_no:
        return _from_requisition_preview(arguments, context, company_id, requisition_no)

    issue_date = _date(arguments.get('issue_date'), 'issue') or date.today().isoformat()
    if issue_date > date.today().isoformat():
        return invalid('A material issue cannot be dated in the future. Ask '
                       'for the issue date again.')

    wanted_project = (arguments.get('project') or '').strip()
    if not wanted_project:
        utils = _issue_utils(context, company_id)
        if utils is None:
            return unavailable('The project list could not be read from ERP. '
                               'Tell the user to try again shortly.')
        projects = [p for p in utils.get('projects') or [] if p.get('project_code')]
        if not projects:
            return invalid('This company has no projects, and every material '
                           'issue is raised against one.')
        if len(projects) > PROJECT_CHOICES:
            return invalid(
                'No project was named, and a material issue is raised against '
                'one.',
                note='Ask the user which project the materials are for. Do NOT '
                     'list or guess one.',
            )
        return proposed(
            'Nothing has been created. The user is being asked which project '
            'the materials are for, on a card on screen. Ask them to pick one, '
            'in one short sentence.',
            Interaction(
                kind=Kind.CHOICE,
                title='Which project are the materials for?',
                options=tuple(
                    Option(clean(p.get('project_code')),
                           f"{clean(p.get('project_name'))} ({clean(p.get('project_code'))})")
                    for p in projects
                ),
                stage=Stage.PREVIEW,
                option_argument='project',
                arguments=_carried(arguments),
            ),
        )

    project_code = _project(context, company_id, wanted_project)
    utils = _issue_utils(context, company_id, project_code)
    if utils is None:
        return unavailable('The warehouses and cost centres could not be read '
                           'from ERP. Tell the user to try again shortly.')
    warehouses = [
        {'id': str(w['id']), 'code': clean(w.get('code'), ''), 'name': clean(w.get('name'), '')}
        for w in utils.get('warehouses') or [] if isinstance(w, dict) and w.get('id')
    ]
    if not warehouses:
        return invalid(
            f'Project {project_code} has no warehouse, and materials are issued '
            f'from one.',
            note='Tell the user a warehouse has to be set up for this project '
                 'first, in Inventory › Warehouse Management.',
        )
    cost_centres = [c for c in utils.get('cost_centers') or []
                    if isinstance(c, dict) and c.get('id')]

    chosen = None
    if (arguments.get('warehouse') or '').strip():
        try:
            chosen = match_warehouse(warehouses, arguments.get('warehouse'))
        except WarehouseProblem as exc:
            return warehouse_problem(exc)
    elif len(warehouses) == 1:
        chosen = warehouses[0]

    chosen_centre = None
    wanted_centre = _key(arguments.get('cost_center'))
    if wanted_centre:
        matches = [c for c in cost_centres
                   if wanted_centre in (_key(c.get('cost_center_name')), str(c.get('id')))]
        chosen_centre = matches[0] if len(matches) == 1 else None
    elif len(cost_centres) == 1:
        chosen_centre = cost_centres[0]

    lines, line_facts = _lines(context, company_id, arguments.get('lines'))

    project_name = next((clean(p.get('project_name')) for p in utils.get('projects') or []
                         if p.get('project_code') == project_code), project_code)
    warnings = []
    if not lines:
        warnings.append('No lines yet. The issue is created empty and the items '
                        'are added on the Material Issue screen.')
    if not cost_centres:
        warnings.append('This project has no cost centre, and one is needed '
                        'before the issue can be submitted for approval.')

    card = Interaction(
        kind=Kind.FORM,
        title='Create this material issue?',
        summary=f'{project_name} ({project_code}) · draft',
        facts=(Fact('Project', f'{project_name} ({project_code})'), *line_facts),
        warnings=tuple(warnings) + (
            'This creates a DRAFT. Nothing leaves stock until it is submitted '
            'and approved on the Material Issue screen.',),
        fields=(
            Field('warehouse_id', 'Issue from warehouse', 'select', required=True,
                  options=tuple(Option(w['id'], warehouse_label(w)) for w in warehouses),
                  value=chosen['id'] if chosen else None),
            Field('cost_center_id', 'Cost centre', 'select',
                  options=tuple(Option(str(c['id']), clean(c.get('cost_center_name')))
                                for c in cost_centres),
                  value=str(chosen_centre['id']) if chosen_centre else None),
            Field('issue_date', 'Issue date', 'date', required=True, value=issue_date),
            Field('purpose', 'Purpose', 'text',
                  value=(arguments.get('purpose') or '').strip() or None),
        ),
        options=(Option('create', 'Create draft issue', Variant.PRIMARY),),
        arguments={'company_id': company_id, 'project_code': project_code,
                   'lines': lines},
        references=links.references(links.material_issues()),
    )
    return proposed(
        'Nothing has been created. ' + ON_SCREEN + ' Do NOT say the issue '
        'exists or give it a number -- ERP numbers it when it is created.',
        card,
    )


def _from_requisition_preview(arguments, context, company_id, requisition_no):
    try:
        payload = get(REQUISITIONS, context, {'search': requisition_no, 'page_size': 10})
    except Exception:
        logger.info('Requisition lookup failed', exc_info=True)
        payload = None
    found = rows(payload)
    if found is None:
        return unavailable('The requisition could not be read from ERP. Tell the '
                           'user to try again shortly.')
    match = [r for r in found
             if clean(r.get('requisition_no'), '').casefold() == requisition_no.casefold()]
    if not match:
        return invalid(
            f'No requisition numbered "{requisition_no}" was found.',
            note='Tell the user exactly that and ask for the requisition number '
                 'as it appears on the Requisition list.',
        )
    requisition = match[0]
    status = clean(requisition.get('requisition_status'), '')
    if status not in ('APPROVED', 'RECIEVED'):
        return invalid(
            f"Requisition {requisition_no} is "
            f"{clean(requisition.get('status_display') or status).lower()}, and "
            f"materials can only be issued against an approved one.",
        )

    issue_date = _date(arguments.get('issue_date'), 'issue') or date.today().isoformat()
    card = Interaction(
        kind=Kind.FORM,
        title='Issue materials against this requisition?',
        summary=f'{requisition_no} · draft',
        facts=(
            Fact('Requisition', requisition_no),
            Fact('Project', clean(requisition.get('project_name'))),
            Fact('From', clean(requisition.get('from_store_name'))),
        ),
        warnings=('This creates a DRAFT with the requisition\'s lines. Nothing '
                  'leaves stock until it is submitted and approved on the '
                  'Material Issue screen.',),
        fields=(
            Field('issue_date', 'Issue date', 'date', required=True, value=issue_date),
            Field('purpose', 'Purpose', 'text',
                  value=(arguments.get('purpose') or '').strip() or None),
        ),
        options=(Option('create', 'Create draft issue', Variant.PRIMARY),),
        arguments={'company_id': company_id,
                   'requisition_id': str(requisition.get('id'))},
        references=links.references(links.material_issues()),
    )
    return proposed(
        'Nothing has been created. ' + ON_SCREEN + ' Do NOT say the issue '
        'exists or give it a number.',
        card,
    )


def create_material_issue(arguments, context):
    """Create the draft. Reached only from a confirmed card."""
    issue_date, problem = resolve_date(arguments.get('issue_date'), date.today())
    if problem:
        return invalid(problem)
    if issue_date > date.today().isoformat():
        return invalid('A material issue cannot be dated in the future. Nothing '
                       'was created.')
    purpose = (arguments.get('purpose') or '').strip()

    if arguments.get('requisition_id'):
        payload = {'requisition_id': arguments['requisition_id'], 'issue_date': issue_date}
        if purpose:
            payload['purpose'] = purpose
        answer = post(CREATE_ISSUE_FROM_REQUISITION, context, payload) or {}
    else:
        if not arguments.get('warehouse_id'):
            return invalid('A warehouse must be chosen. Nothing was created.')
        payload = {
            'warehouse_id': arguments['warehouse_id'],
            'project_code': arguments.get('project_code'),
            'issue_date': issue_date,
            'lines': list(arguments.get('lines') or []),
        }
        if arguments.get('cost_center_id'):
            payload['cost_center_id'] = arguments['cost_center_id']
        if purpose:
            payload['purpose'] = purpose
        answer = post(CREATE_ISSUE, context, payload) or {}

    issue = body(answer)
    issue_no = clean(issue.get('issue_no'))
    lines = issue.get('line_items') if isinstance(issue.get('line_items'), list) else None
    counted = f' with {len(lines)} line(s)' if lines is not None else ''
    return ok(
        f'Material issue {issue_no} created as a draft{counted}.',
        note='Tell the user it is a draft: nothing has left stock. To issue the '
             'materials they submit it for approval on the Material Issue '
             'screen, which needs a cost centre and at least one line.',
        data=issue,
        references=links.references(
            links.material_issue(issue.get('id'), issue.get('company')
                                 or arguments.get('company_id')),
            links.material_issues(),
        ),
    )


# ---------------------------------------------------------------------------

COMPANY_ARG = {
    'type': 'string',
    'description': ('Which company, by name. Only when the user works in more '
                    'than one and has said which.'),
}
WAREHOUSE_ARG = {
    'type': 'string',
    'description': ('A warehouse by its code or name, exactly as the user said '
                    'it (e.g. "JS.R"). Only when the user named one.'),
}
DATE_FROM = {'type': 'string', 'description': 'From date, YYYY-MM-DD. Only if the user gave one.'}
DATE_TO = {'type': 'string', 'description': 'To date, YYYY-MM-DD. Only if the user gave one.'}
SEARCH = {'type': 'string', 'description': 'A document number or word to search for.'}
DOCUMENT_STATUS_ARG = {
    'type': 'string',
    'description': ('One status: draft, pending, approved, rejected or reversed. '
                    'Leave out to count all of them.'),
}

register_tool(ToolSpec(
    name='list_items',
    description=(
        "How many items the Item Catalogue has, and which -- the same total "
        "the Items page shows. Use for 'how many items do we have', 'total "
        "items in the company', 'how many materials/services'. Optional: a "
        "search word, an item type (stock item, service, tool, producible) "
        "and active/inactive. To look up one item's SKU or unit, use "
        "search_catalogue_items instead."
    ),
    summary='Count and list the items in the Item Catalogue',
    service='erp',
    parameters={
        'type': 'object',
        'properties': {
            'search': {'type': 'string', 'description': 'Part of an item name or SKU.'},
            'item_type': {'type': 'string', 'description':
                          'stock item, service, tool or producible. Only if the user said.'},
            'active': {'type': 'string', 'description':
                       '"true" for active only, "false" for inactive only. '
                       'Leave out for all, as the Items page does.'},
            'company': COMPANY_ARG,
        },
        'required': [],
    },
    handler=list_items,
    requires=(('item', 'view'),),
    scope=Scope.COMPANY,
    triggers=('items', 'item', 'catalogue', 'catalog', 'materials'),
    phrases=('how many items', 'total items', 'total item', 'number of items',
             'items do we have', 'items in the company', 'item count',
             'how many materials', 'items are there', 'items in inventory'),
))

register_tool(ToolSpec(
    name='list_stock_balance',
    description=(
        "The stock actually on hand, per item, as the Stock Management page "
        "shows it -- quantity, available quantity and value, with totals. Use "
        "for 'what is in the JS.R warehouse', 'how much stock is in "
        "<warehouse>', 'how much cement do we have in stock'. Pass the "
        "warehouse exactly as the user named it (code or name)."
    ),
    summary='Stock on hand per item, optionally in one warehouse',
    service='erp',
    parameters={
        'type': 'object',
        'properties': {
            'warehouse': WAREHOUSE_ARG,
            'item': {'type': 'string', 'description': 'Part of an item name or SKU.'},
            'company': COMPANY_ARG,
        },
        'required': [],
    },
    handler=list_stock_balance,
    requires=(('warehouse-stock-balance', 'view'),),
    scope=Scope.COMPANY,
    triggers=('stock', 'warehouse', 'store', 'balance', 'on hand', 'inventory'),
    phrases=('stock in', 'in the warehouse', 'in warehouse', 'stock balance',
             'stock on hand', 'how much stock', 'in stock', 'what is in the',
             'warehouse stock', 'store stock'),
))

register_tool(ToolSpec(
    name='list_stock_transfers',
    description=(
        "How many stock transfers there are, and which -- the same total the "
        "Stock Transfer list shows. Use for 'how many stock transfer entries "
        "are in the list', 'pending stock transfers', 'transfers from JS.R'. "
        "Optional: status, from/to warehouse, dates, search."
    ),
    summary='Count and list stock transfers',
    service='erp',
    parameters={
        'type': 'object',
        'properties': {
            'status': DOCUMENT_STATUS_ARG,
            'from_warehouse': WAREHOUSE_ARG,
            'to_warehouse': WAREHOUSE_ARG,
            'date_from': DATE_FROM,
            'date_to': DATE_TO,
            'search': SEARCH,
            'company': COMPANY_ARG,
        },
        'required': [],
    },
    handler=list_stock_transfers,
    requires=(('stock-transfer', 'view'),),
    scope=Scope.COMPANY,
    triggers=('transfer', 'transfers', 'transferred'),
    phrases=('stock transfer', 'stock transfers', 'transfer entries',
             'transfer entry', 'transfer list', 'how many transfers',
             'transfers are there'),
))

register_tool(ToolSpec(
    name='list_material_issues',
    description=(
        "How many material issues there are, and which -- the same total the "
        "Material Issue list shows. Use for 'how many material issues', "
        "'draft material issues', 'issues from JS.R this month'. Optional: "
        "status, warehouse, project, dates, search. To CREATE one, use "
        "create_material_issue."
    ),
    summary='Count and list material issues',
    service='erp',
    parameters={
        'type': 'object',
        'properties': {
            'status': DOCUMENT_STATUS_ARG,
            'warehouse': WAREHOUSE_ARG,
            'project': {'type': 'string', 'description':
                        'A project name or code, as the user said it.'},
            'date_from': DATE_FROM,
            'date_to': DATE_TO,
            'search': SEARCH,
            'company': COMPANY_ARG,
        },
        'required': [],
    },
    handler=list_material_issues,
    requires=(('material-issue', 'view'),),
    scope=Scope.COMPANY,
    triggers=('issued',),
    phrases=('material issues', 'material issue', 'materials issues', 'material issue list',
             'how many material issue', 'issue entries', 'issues are there'),
))

register_tool(ToolSpec(
    name='list_requisitions',
    description=(
        "How many requisitions there are, by status, and which -- the same "
        "total the Requisition list shows. Use for 'how many requisitions', "
        "'pending requisitions', 'approved requisitions for <project>'. "
        "Optional: status (draft, submitted, approved, rejected, received; "
        "several comma-separated), priority, project, from/to warehouse, "
        "dates, search. Covers the user's own company."
    ),
    summary='Count and list requisitions',
    service='erp',
    parameters={
        'type': 'object',
        'properties': {
            'status': {'type': 'string', 'description':
                       'draft, submitted, approved, rejected or received; '
                       'comma-separated for several. Leave out for all.'},
            'priority': {'type': 'string', 'description': 'low, medium, high or urgent.'},
            'project': {'type': 'string', 'description':
                        'A project name or code, as the user said it.'},
            'from_warehouse': WAREHOUSE_ARG,
            'to_warehouse': WAREHOUSE_ARG,
            'date_from': DATE_FROM,
            'date_to': DATE_TO,
            'search': SEARCH,
            'company': COMPANY_ARG,
        },
        'required': [],
    },
    handler=list_requisitions,
    requires=(('requisition-list', 'view'), ('approved-requisitions', 'view')),
    requires_mode='any',
    scope=Scope.COMPANY,
    triggers=('requisition', 'requisitions'),
    phrases=('how many requisitions', 'requisition list', 'pending requisitions',
             'approved requisitions', 'requisitions are there',
             'number of requisitions', 'total requisitions'),
))

register_tool(ToolSpec(
    name='create_material_issue',
    description=(
        "Create a material issue (MIN) -- materials issued out of a warehouse "
        "to a project. Use when the user asks to create, raise or make a "
        "material issue, or to issue materials. Either against an approved "
        "requisition (pass its number) or free-form: a project, a warehouse "
        "and optionally lines of item and quantity.\n\n"
        "This does NOT create anything on its own. The user is shown a card "
        "with the project's real warehouses and cost centres and confirms. It "
        "creates a DRAFT; submitting it for approval is done on the Material "
        "Issue screen."
    ),
    summary='Create a material issue (you confirm the details first)',
    service='erp',
    parameters={
        'type': 'object',
        'properties': {
            'project': {'type': 'string', 'description':
                        'The project the materials are for, as the user said it.'},
            'warehouse': {'type': 'string', 'description':
                          'The warehouse to issue from, by code or name, if said.'},
            'requisition': {'type': 'string', 'description':
                            'An approved requisition number, if issuing against one.'},
            'lines': {
                'type': 'array',
                'description': 'Items and quantities, if the user gave them.',
                'items': {
                    'type': 'object',
                    'properties': {
                        'item': {'type': 'string', 'description': 'Item name or SKU.'},
                        'quantity': {'type': 'number'},
                    },
                },
            },
            'cost_center': {'type': 'string', 'description': 'Cost centre name, if said.'},
            'issue_date': {'type': 'string', 'description': 'YYYY-MM-DD. Defaults to today.'},
            'purpose': {'type': 'string', 'description': 'Why, if the user said.'},
            'company': COMPANY_ARG,
        },
        'required': [],
    },
    handler=create_material_issue,
    preview=create_material_issue_preview,
    requires=(('material-issue', 'create'),),
    scope=Scope.COMPANY,
    mutating=True,
    confirm=Confirm.ALWAYS,
    # Phrases only. "issue" alone is how people describe a problem, and a
    # single-word trigger on a write tool puts it in front of "I have an issue
    # with my leave".
    triggers=(),
    phrases=('create material issue', 'create a material issue',
             'create materials issue', 'create a materials issue',
             'new material issue', 'raise a material issue',
             'make a material issue', 'issue materials', 'issue material',
             'material issue for'),
    denied_hint=(
        'You do not have permission to create material issues. Your Nexora '
        'administrator can grant you material-issue:create.'
    ),
))
