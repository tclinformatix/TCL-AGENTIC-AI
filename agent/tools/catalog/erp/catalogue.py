"""The Item Catalogue: finding an item, adding one, correcting one.

A budget line points at a catalogue item -- `BOQBudgetingLine.boq_item` is a
hard foreign key -- so a material that is not in the catalogue cannot be
budgeted. The assistant used to stop there: "I cannot add or update the
catalogue because no Nexora tool is available for that action. Please create
or match it in Item Catalogue, then retry." These are that tool.

Three, in the usual shape. The search reads. The two writes build a card from
lists ERP owns -- sub-categories and units are ids no model can know -- and
only a click on the card reaches ERP.

**The SKU is ERP's to generate.** It is derived from the sub-category inside a
transaction and is not a writable field; nothing here proposes one.

**ERP does not refuse a second item of the same name.** The SKU is unique, the
name is not, so "Cement" can be created twice and a budget then has two
cements to choose between. The create card looks first and says so.
"""
import logging

from agent import links
from agent.interactions import (ON_SCREEN, Fact, Field, Interaction, Kind,
                                Option, Stage, Variant)

from ...registry import Confirm, Scope, ToolSpec, register_tool
from ...results import empty, invalid, layout, ok, proposed, unavailable
from .._erp_http import body, clean, fetch_all, get, patch, post
from ._scope import CompanyAmbiguous, CompanyUnavailable, company_problem, resolve_company

logger = logging.getLogger('nexora_ai.agent')

SEARCH = '/api/inventory-management/item/search/'
ITEM_UTILS = '/api/inventory-management/item/utils/'
SUB_CATEGORIES = '/api/inventory-management/item-category/fetch-sub-categories/'
CREATE_ITEM = '/api/inventory-management/item/create-item/'
UPDATE_ITEM = '/api/inventory-management/item/{id}/update-item/'

LIST_LIMIT = 40
CHOICE_LIMIT = 200

#: The item types ERP knows, as a person would say them. ERP requires at least
#: one and will not have a stock item that is also a service.
ITEM_TYPES = (
    ('is_stock_item', 'Stock item (material)'),
    ('is_service', 'Service (labour, hire, subcontract)'),
    ('is_tool', 'Tool'),
    ('is_producible', 'Produced in-house'),
)


def _company(arguments, context):
    try:
        return resolve_company(context, arguments.get('company')), None
    except (CompanyUnavailable, CompanyAmbiguous) as exc:
        return None, company_problem(exc)


def search_items(context, company_id, term, limit=LIST_LIMIT):
    """``(rows, truncated)``, or ``(None, False)`` if the search failed."""
    try:
        payload = get(SEARCH, context, {
            'company_id': company_id, 'q': term, 'limit': limit,
        }) or {}
    except Exception:
        logger.info('Item search failed for %r', term, exc_info=True)
        return None, False
    found = payload.get('results')
    if not isinstance(found, list):
        return None, False
    return found, bool(payload.get('truncated'))


def _item_line(row):
    kind = 'service' if row.get('is_service') else 'item'
    return (f"- {clean(row.get('name'))} [{clean(row.get('sku'))}] · "
            f"{clean(row.get('base_uom'))} · {clean(row.get('sub_category'))} · {kind}")


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------

def search_catalogue_items(arguments, context):
    company_id, problem = _company(arguments, context)
    if problem:
        return problem

    term = (arguments.get('query') or '').strip()
    found, truncated = search_items(context, company_id, term)
    if found is None:
        return unavailable(
            'The Item Catalogue could not be read from ERP. Tell the user to '
            'try again shortly.'
        )
    if not found:
        return empty(
            f'No active item in the Item Catalogue matches "{term}".'
            if term else 'The Item Catalogue has no active items.',
            note='If the user needs this item, offer to add it with '
                 'create_catalogue_item.',
        )

    more = ('\n(There are more matches than are shown; a narrower search will '
            'find the rest.)' if truncated else '')
    # A search page, not a count: capped at LIST_LIMIT and active items only.
    # Worded so it cannot be read back as "the company has 40 items" -- the
    # total is `list_items`'s, which reads the Items page's own count.
    return ok(
        f'{len(found)} active catalogue item(s) found'
        + (f' matching "{term}"' if term else '')
        + (f' (a search shows at most {LIST_LIMIT})' if truncated or len(found) >= LIST_LIMIT
           else '') + ':\n'
        + '\n'.join(_item_line(row) for row in found) + more,
        note='The code in square brackets is the SKU. Use it when adding the '
             'item to a budget. This is a search result, NOT the number of '
             'items the company has; for that, use list_items.',
        data=found,
        display=layout(
            title='Item Catalogue' + (f' — "{term}"' if term else ''),
            facts=[('Items', len(found))],
            columns=('Item', 'SKU', 'Unit', 'Sub-category', 'Type'),
            rows=[
                [clean(row.get('name')), clean(row.get('sku')),
                 clean(row.get('base_uom')), clean(row.get('sub_category')),
                 'Service' if row.get('is_service') else 'Item']
                for row in found
            ],
            notes=['There are more matches than are shown; search with a more '
                   'specific name to find the rest.'] if truncated else (),
        ),
    )


# ---------------------------------------------------------------------------
# Create
# ---------------------------------------------------------------------------

def _sub_categories(context, company_id):
    try:
        found, _total, _truncated = fetch_all(
            SUB_CATEGORIES, context, {'company_id': company_id},
            'sub_categories', fetch=get,
        )
    except Exception:
        logger.warning('Could not read item sub-categories', exc_info=True)
        return None
    if found is None:
        return None
    return [
        Option(str(row.get('id')),
               f"{clean(row.get('category_name'))} › {clean(row.get('name'))}")
        for row in found[:CHOICE_LIMIT]
        if isinstance(row, dict) and row.get('id')
    ]


def _units(context, company_id):
    try:
        payload = get(ITEM_UTILS, context, {'company_id': company_id}) or {}
    except Exception:
        logger.warning('Could not read units of measure', exc_info=True)
        return None
    found = payload.get('uom')
    if not isinstance(found, list):
        return None
    return [
        Option(str(row.get('id')),
               f"{clean(row.get('symbol'))} — {clean(row.get('name'))}")
        for row in found[:CHOICE_LIMIT]
        if isinstance(row, dict) and row.get('id')
    ]


def _squash(text):
    return ''.join(ch for ch in str(text or '').lower() if ch.isalnum())


def _match(options, wanted, part=None):
    """The option the user named, or ``None``. Exact, then a single partial."""
    if not wanted or not options:
        return None
    needle = _squash(wanted)
    if not needle:
        return None

    def pieces(option):
        return [_squash(piece) for piece in
                option.label.replace('›', '—').split('—')]

    exact = [o for o in options if needle in pieces(o) or o.id == str(wanted).strip()]
    if len(exact) == 1:
        return exact[0]
    if exact:
        return None
    partial = [o for o in options if needle in _squash(o.label)]
    return partial[0] if len(partial) == 1 else None


def _match_type(wanted):
    needle = str(wanted or '').strip().lower()
    if not needle:
        return None
    if any(word in needle for word in ('service', 'labour', 'labor', 'hire',
                                       'subcontract', 'overhead')):
        return 'is_service'
    if 'tool' in needle:
        return 'is_tool'
    if 'produc' in needle:
        return 'is_producible'
    if any(word in needle for word in ('stock', 'material', 'raw', 'item')):
        return 'is_stock_item'
    return None


def create_catalogue_item_preview(arguments, context):
    company_id, problem = _company(arguments, context)
    if problem:
        return problem

    name = ' '.join((arguments.get('name') or '').split())
    if len(name) < 2:
        return invalid(
            'No item name was given. Ask the user what the item is called.'
        )

    sub_categories = _sub_categories(context, company_id)
    units = _units(context, company_id)
    if sub_categories is None or units is None:
        return unavailable(
            'The catalogue categories or units could not be read from ERP, so '
            'the item cannot be set up. Tell the user to try again shortly.'
        )
    if not sub_categories:
        return invalid(
            'This company has no item sub-categories yet, and every catalogue '
            'item belongs to one.',
            note='Tell the user an item category and sub-category have to be '
                 'created first, in Inventory › Item Category.',
        )
    if not units:
        return invalid(
            'This company has no units of measure yet, and every catalogue '
            'item needs one.',
            note='Tell the user a unit has to be created first, in Inventory.',
        )

    warnings = []
    existing, _truncated = search_items(context, company_id, name, limit=10)
    same = [row for row in (existing or [])
            if _squash(row.get('name')) == _squash(name)]
    if same:
        # Not refused: two genuinely different items can share a name across
        # sub-categories. But it is the commonest way a catalogue grows
        # duplicates, so it is said before the click, with the SKU to use
        # instead.
        warnings.append(
            f"An item called \"{clean(same[0].get('name'))}\" already exists "
            f"(SKU {clean(same[0].get('sku'))}). Only create this if it is a "
            f"different item."
        )
    elif existing:
        close = ', '.join(
            f"{clean(row.get('name'))} ({clean(row.get('sku'))})"
            for row in existing[:3]
        )
        warnings.append(f'Similar items already in the catalogue: {close}.')

    chosen_sub = _match(sub_categories, arguments.get('sub_category')) \
        or _match(sub_categories, arguments.get('category'))
    chosen_unit = _match(units, arguments.get('unit'))
    chosen_type = _match_type(arguments.get('item_type'))

    card = Interaction(
        kind=Kind.FORM,
        title='Add this item to the Item Catalogue?',
        summary=name,
        warnings=tuple(warnings),
        fields=(
            Field('name', 'Item name', 'text', required=True, value=name),
            Field('sub_category', 'Category › sub-category', 'select',
                  required=True, options=tuple(sub_categories),
                  value=chosen_sub.id if chosen_sub else None),
            Field('unit', 'Unit of measure', 'select', required=True,
                  options=tuple(units),
                  value=chosen_unit.id if chosen_unit else None),
            Field('item_type', 'Type', 'select', required=True,
                  options=tuple(Option(key, label) for key, label in ITEM_TYPES),
                  value=chosen_type),
            Field('description', 'Description', 'text',
                  value=(arguments.get('description') or '').strip() or None),
        ),
        options=(Option('create', 'Add to catalogue', Variant.PRIMARY),),
        # The SKU is generated by ERP from the sub-category; nothing here may
        # propose one.
        arguments={'company_id': company_id},
    )

    return proposed(
        'Nothing has been added. ' + ON_SCREEN + ' Do NOT say the item exists '
        'or give it a SKU — ERP generates the SKU when it is created.',
        card,
    )


def create_catalogue_item(arguments, context):
    """Create it. Reached only from a confirmed card."""
    item_type = arguments.get('item_type')
    if item_type not in dict(ITEM_TYPES):
        return invalid('An item type must be chosen. Nothing was added.')

    unit = arguments.get('unit')
    payload = {
        'company': arguments.get('company_id'),
        'sub_category': arguments.get('sub_category'),
        'name': ' '.join((arguments.get('name') or '').split()),
        # One unit for all three. ERP wants a base, a purchase and a sale unit;
        # an item that is bought and issued in the same unit -- nearly all of
        # them -- has the same one in each, and a conversion can be set up on
        # the item screen for the rest.
        'base_uom': unit,
        'purchase_uom': unit,
        'sale_uom': unit,
        'is_stock_item': item_type == 'is_stock_item',
        'is_service': item_type == 'is_service',
        'is_tool': item_type == 'is_tool',
        'is_producible': item_type == 'is_producible',
        'is_active': True,
    }
    description = (arguments.get('description') or '').strip()
    if description:
        payload['description'] = description

    answer = body(post(CREATE_ITEM, context, payload) or {})
    return ok(
        f"Item added to the catalogue: {clean(answer.get('name'))}, "
        f"SKU {clean(answer.get('sku'))}.",
        note='It can now be used on a budget. If the user was adding a budget '
             'item, carry on with that using this SKU.',
        data=answer,
    )


# ---------------------------------------------------------------------------
# Update
# ---------------------------------------------------------------------------

def _one_item(context, company_id, wanted):
    """``(item, result)`` -- the catalogue item meant, or what to say instead."""
    found, _truncated = search_items(context, company_id, wanted, limit=15)
    if found is None:
        return None, unavailable(
            'The Item Catalogue could not be read from ERP. Tell the user to '
            'try again shortly.'
        )
    exact = [row for row in found
             if str(row.get('sku') or '').casefold() == wanted.casefold()
             or _squash(row.get('name')) == _squash(wanted)]
    pool = exact or found
    if not pool:
        return None, invalid(
            f'No active catalogue item matches "{wanted}".',
            note='Ask the user for the item name or SKU.',
        )
    if len(pool) > 1:
        return None, pool
    return pool[0], None


def update_catalogue_item_preview(arguments, context):
    company_id, problem = _company(arguments, context)
    if problem:
        return problem

    wanted = (arguments.get('item') or '').strip()
    if not wanted:
        return invalid('No item was named. Ask which catalogue item to change.')

    item, other = _one_item(context, company_id, wanted)
    if isinstance(other, list):
        carried = {key: arguments.get(key) or '' for key in
                   ('new_name', 'description', 'active', 'company')}
        return proposed(
            'Nothing has been changed. More than one catalogue item matches, '
            'and they are shown on screen to pick from. Ask which one, in one '
            'short sentence. Do NOT name or guess one.',
            Interaction(
                kind=Kind.CHOICE,
                title='Which catalogue item?',
                summary=f'Matching "{wanted}"',
                options=tuple(
                    Option(str(row.get('sku')),
                           f"{clean(row.get('name'))} [{clean(row.get('sku'))}]")
                    for row in other[:15] if row.get('sku')
                ),
                stage=Stage.PREVIEW,
                option_argument='item',
                arguments=carried,
            ),
        )
    if other is not None:
        return other

    if not item.get('id'):
        return unavailable(
            'ERP did not return an id for that item, so it cannot be changed '
            'from here. Tell the user to edit it in Inventory › Item.'
        )

    active = str(arguments.get('active') or '').strip().lower()
    card = Interaction(
        kind=Kind.FORM,
        title='Update this catalogue item?',
        summary=f"{clean(item.get('name'))} · SKU {clean(item.get('sku'))}",
        facts=(
            Fact('SKU', clean(item.get('sku'))),
            Fact('Unit', clean(item.get('base_uom'))),
            Fact('Sub-category', clean(item.get('sub_category'))),
        ),
        warnings=('The SKU, unit and sub-category are not changed here. Change '
                  'those on the item screen, where stock and open documents '
                  'are checked.',),
        fields=(
            Field('name', 'Item name', 'text', required=True,
                  value=(arguments.get('new_name') or '').strip()
                        or clean(item.get('name'))),
            Field('description', 'Description', 'text',
                  value=(arguments.get('description') or '').strip() or None),
            Field('is_active', 'Status', 'select', required=True,
                  options=(Option('true', 'Active'), Option('false', 'Inactive')),
                  value='false' if active in ('false', 'no', 'inactive',
                                              'deactivate') else 'true'),
        ),
        options=(Option('update', 'Update item', Variant.PRIMARY),),
        arguments={'company_id': company_id, 'item_id': str(item['id']),
                   'sku': str(item.get('sku') or '')},
    )
    return proposed(
        'Nothing has been changed. ' + ON_SCREEN + ' Do NOT say the item has '
        'been updated.',
        card,
    )


def update_catalogue_item(arguments, context):
    """Update it. Reached only from a confirmed card."""
    item_id = arguments.get('item_id')
    if not item_id:
        return invalid('No catalogue item was chosen. Nothing was changed.')

    payload = {
        'name': ' '.join((arguments.get('name') or '').split()),
        'is_active': str(arguments.get('is_active')).lower() != 'false',
    }
    description = (arguments.get('description') or '').strip()
    if description:
        payload['description'] = description

    answer = patch(UPDATE_ITEM.format(id=item_id), context, payload) or {}
    updated = body(answer)
    return ok(
        f"Catalogue item updated: {clean(updated.get('name') or payload['name'])}, "
        f"SKU {clean(updated.get('sku') or arguments.get('sku'))}.",
        data=updated,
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
    name='search_catalogue_items',
    description=(
        "Search the Item Catalogue (inventory items: materials, services, "
        "tools) by name or SKU. Use this to check whether an item exists, to "
        "find its SKU and unit, or to list items matching a word. Returns "
        "candidates; never assume which one the user means when several "
        "match. It does NOT count the catalogue: for how many items there "
        "are, use list_items."
    ),
    summary='Search the Item Catalogue',
    service='erp',
    parameters={
        'type': 'object',
        'properties': {
            'query': {
                'type': 'string',
                'description': 'Part of the item name or SKU, e.g. "cement".',
            },
            'company': COMPANY_ARG,
        },
        'required': [],
    },
    handler=search_catalogue_items,
    requires=(('item', 'view'),),
    scope=Scope.COMPANY,
    triggers=('item', 'items', 'catalogue', 'catalog', 'sku', 'material',
              'materials', 'inventory'),
    phrases=('item catalogue', 'item catalog', 'in the catalogue',
             'catalogue item', 'find the item', 'search item'),
))

register_tool(ToolSpec(
    name='create_catalogue_item',
    description=(
        "Add a new item to the Item Catalogue — a material, a service, a tool. "
        "Use this when the user asks to add or create a catalogue or inventory "
        "item, and when a budget cannot be built because a material is not in "
        "the catalogue yet.\n\n"
        "This does NOT create anything on its own. It shows the user a form "
        "with the real sub-categories and units to pick from, warns if an "
        "item of that name already exists, and they confirm. The SKU is "
        "generated by ERP — never invent one."
    ),
    summary='Add an item to the Item Catalogue (you confirm the details first)',
    service='erp',
    parameters={
        'type': 'object',
        'properties': {
            'name': {
                'type': 'string',
                'description': 'What the item is called, e.g. "Picket brick".',
            },
            'sub_category': {
                'type': 'string',
                'description': 'Its sub-category, if the user said. They are '
                               'shown the real list.',
            },
            'category': {
                'type': 'string',
                'description': 'Its category, if the user said.',
            },
            'unit': {
                'type': 'string',
                'description': 'Unit of measure, if the user said — e.g. '
                               '"Nos", "KG", "Cum".',
            },
            'item_type': {
                'type': 'string',
                'description': 'One of: stock item, service, tool, produced. '
                               'Leave out if the user did not say.',
            },
            'description': {
                'type': 'string',
                'description': 'A description, if the user gave one.',
            },
            'company': COMPANY_ARG,
        },
        'required': ['name'],
    },
    handler=create_catalogue_item,
    preview=create_catalogue_item_preview,
    requires=(('item', 'create'),),
    scope=Scope.COMPANY,
    mutating=True,
    confirm=Confirm.ALWAYS,
    triggers=('add', 'create', 'new', 'item', 'catalogue', 'catalog', 'material',
              'sku'),
    phrases=('add to the catalogue', 'add to catalogue', 'create an item',
             'new catalogue item', 'add an item to the catalogue',
             'add the item', 'create the item', 'not in the catalogue'),
    denied_hint=(
        'You do not have permission to add items to the Item Catalogue. Your '
        'Nexora administrator can grant you item:create.'
    ),
))

register_tool(ToolSpec(
    name='update_catalogue_item',
    description=(
        "Change an existing Item Catalogue entry: rename it, change its "
        "description, or make it active or inactive. Name the item by its "
        "name or SKU.\n\n"
        "This does NOT change anything on its own — the user confirms on a "
        "card. The SKU, unit and sub-category cannot be changed here."
    ),
    summary='Update an Item Catalogue entry (you confirm first)',
    service='erp',
    parameters={
        'type': 'object',
        'properties': {
            'item': {
                'type': 'string',
                'description': 'Which item: its name or SKU.',
            },
            'new_name': {
                'type': 'string',
                'description': 'The new name, if it is being renamed.',
            },
            'description': {
                'type': 'string',
                'description': 'The new description, if given.',
            },
            'active': {
                'type': 'string',
                'description': '"true" or "false", if the user is activating '
                               'or deactivating it.',
            },
            'company': COMPANY_ARG,
        },
        'required': ['item'],
    },
    handler=update_catalogue_item,
    preview=update_catalogue_item_preview,
    requires=(('item', 'update'),),
    scope=Scope.COMPANY,
    mutating=True,
    confirm=Confirm.ALWAYS,
    triggers=('update', 'edit', 'rename', 'change', 'item', 'catalogue',
              'catalog', 'deactivate', 'activate'),
    phrases=('update the catalogue', 'update catalogue', 'rename the item',
             'update the item', 'edit the item', 'change the item',
             'deactivate the item'),
    denied_hint=(
        'You do not have permission to change Item Catalogue entries. Your '
        'Nexora administrator can grant you item:update.'
    ),
))
