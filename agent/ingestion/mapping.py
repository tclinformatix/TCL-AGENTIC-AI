"""From what the document said to what ERP's bulk spec accepts.

The gap between the two is small but every part of it is a decision, and the
decisions are here rather than spread through the pipeline so they can be
argued with in one place.

ERP's `boq-item` spec (`project_management/boq_management/bulk_upload/specs/
boq_item.py`) wants, per row: `boq_header_code`, `reference_to_client_BOQ`,
`item_name`, `description`, `unit_code`, `quantity`, `rate`, and optionally
`estimated_cost`. Three of those need a judgement:

**`reference_to_client_BOQ` gets the document's item code.** It is a free-text
field with no master behind it -- there is no schedule-of-rates table in the
ERP -- and `4.07.01.03.02` is exactly the "client's own reference" it is for.

**`item_name` is invented, because the document has no such field.** ERP
requires a short name and a BOQ has only a paragraph. So the first clause of
the description becomes the name and the whole paragraph stays as the
description. Truncating rather than summarising is deliberate: a summary would
be the one field on the row that a language model wrote, and it would be the
field people read first.

**`unit_code` has to match a UoM ERP already has**, exactly and
case-insensitively (`_lookups.uom_map` resolves on `symbol`). A BOQ writes
`Cum`, `Sqm`, `m`, `MT`, `Each`, `Lot`, `Hr.`; a company's UoM table might
spell those `CUM`, `M3`, `SQM`. Matching is left to ERP -- it owns the list --
but the obvious spelling differences are normalised here so a whole BOQ does
not fail on a full stop. **Nothing is guessed**: an unrecognised unit is passed
through as written and ERP reports it per row, which is a question for a person
rather than a silent substitution.

Rows that failed the arithmetic check are mapped like any other and keep their
flag. They are *not* dropped: the review screen shows them with the problem
attached, and a person decides. Dropping them would mean the assistant quietly
deciding which lines of somebody's BOQ do not exist.
"""
import logging
import re

from .arithmetic import AMOUNT_MISMATCH, NO_RATE, OK, UNVERIFIED, to_decimal

logger = logging.getLogger('nexora_ai.agent')

#: How long an `item_name` may be. ERP's column is 200; this is shorter on
#: purpose, because the name is a label in a table rather than a sentence.
NAME_LIMIT = 90

#: Spellings that mean the same unit, normalised towards what a BOQ prints.
#: Only unambiguous ones -- this is here to stop 'Cum.' failing against 'Cum',
#: not to translate between measurement systems.
UNIT_ALIASES = {
    'cum': 'Cum', 'cu.m': 'Cum', 'cu m': 'Cum', 'm3': 'Cum', 'cubic metre': 'Cum',
    'sqm': 'Sqm', 'sq.m': 'Sqm', 'sq m': 'Sqm', 'm2': 'Sqm', 'square metre': 'Sqm',
    'rm': 'm', 'rmt': 'm', 'metre': 'm', 'meter': 'm', 'lm': 'm',
    'mt': 'MT', 'm.ton': 'MT', 'metric ton': 'MT', 'ton': 'MT',
    'kg': 'kg', 'kgs': 'kg',
    'nos': 'Each', 'no': 'Each', 'no.': 'Each', 'each': 'Each', 'pcs': 'Each',
    'ls': 'Lot', 'l.s': 'Lot', 'lump sum': 'Lot', 'lot': 'Lot',
    'hr': 'Hr', 'hrs': 'Hr', 'hour': 'Hr',
    'per site': 'Lot', 'per bore hole': 'Each',
}

_CLAUSE = re.compile(r'\s*[:.;—-]\s|\s{2,}')


def clean_unit(unit):
    """A unit as ERP is most likely to spell it, or the original.

    Never blank and never guessed. An unrecognised unit is returned as written
    so ERP can say "‘Rmt’ was not found for this company" against that row --
    which is a question a person can answer, unlike a unit quietly replaced
    with a plausible neighbour.
    """
    if unit is None:
        return None
    text = str(unit).strip()
    if not text:
        return None
    key = text.lower().rstrip('.').strip()
    return UNIT_ALIASES.get(key, text)


def item_name_from(description):
    """A short label, taken from the description rather than written.

    The first clause of a BOQ description is almost always the name of the
    work -- "RCC-30SCBP: Reinforced cement concrete work for cast-in-situ
    pile..." -- so the split does most of the job, and a hard truncation
    catches the rest.
    """
    text = ' '.join(str(description or '').split())
    if not text:
        return ''
    first = _CLAUSE.split(text, 1)[0].strip()
    # A leading tag like "RCC-30SCBP" is an identifier, not a name; keep it
    # with what follows rather than alone.
    if len(first) <= 12 and len(text) > len(first):
        rest = text[len(first):].lstrip(' :.-—')
        first = f'{first}: {_CLAUSE.split(rest, 1)[0].strip()}'.strip()
    if len(first) > NAME_LIMIT:
        first = first[:NAME_LIMIT].rsplit(' ', 1)[0] + '…'
    return first or text[:NAME_LIMIT]


def map_rows(checked_rows):
    """``(rows, warnings)`` -- every checked row in ERP's shape, plus its flag.

    The ERP payload and the review metadata travel together on one row: the
    keys ERP's spec reads are top level, and everything a reviewer needs
    (`flag`, `page`, `bill_section`) rides alongside. The commit step strips
    the extras; the review screen uses them. One object means the row a person
    approved and the row that gets sent cannot drift apart.
    """
    rows = []
    warnings = []
    unmatched_units = set()
    missing_units = 0

    for entry in checked_rows:
        description = ' '.join(str(entry.get('description') or '').split())
        if not description:
            continue

        unit = clean_unit(entry.get('unit'))
        if unit is None:
            missing_units += 1
        elif unit == str(entry.get('unit') or '').strip() and unit.lower() not in UNIT_ALIASES:
            unmatched_units.add(unit)

        quantity = to_decimal(entry.get('quantity'))
        rate = to_decimal(entry.get('rate'))
        amount = to_decimal(entry.get('amount'))

        # A Lot or a lump-sum line -- "Mob for Pile Integrity Test", 38,651.35
        # with no quantity and no rate -- is a real BOQ line that ERP cannot
        # store as it stands, because quantity and rate are both required. One
        # of quantity 1 at the full amount is the only faithful reading, and it
        # is *marked* rather than done quietly so the review screen can show
        # what was assumed.
        assumed = False
        if quantity is None and rate is None and amount is not None:
            quantity, rate, assumed = to_decimal('1'), amount, True

        rows.append({
            # --- what ERP's boq-item spec reads ---
            'reference_to_client_BOQ': entry.get('item_code') or '',
            'item_name': item_name_from(description),
            'description': description,
            'unit_code': unit or '',
            'quantity': str(quantity) if quantity is not None else '',
            'rate': str(rate) if rate is not None else '',
            # Left blank on purpose when it is derivable: ERP recomputes it as
            # quantity x rate and rejects a value that disagrees by more than
            # 0.005. Our figure came from rounded inputs (see `arithmetic`), so
            # sending it would fail ERP's tighter check on lines that are fine.
            'estimated_cost': '',

            # --- what the review screen reads, stripped before sending ---
            'flag': entry.get('flag', UNVERIFIED),
            'flag_note': entry.get('flag_note', ''),
            'assumed_lump_sum': assumed,
            'stated_amount': str(amount) if amount is not None else '',
            'sl_no': entry.get('sl_no'),
            'bill_section': entry.get('bill_section'),
            'page': entry.get('page'),
        })

    if missing_units:
        warnings.append(
            f'{missing_units} line(s) have no unit. ERP needs one for every '
            f'line, so those need a unit choosing before they can be imported.'
        )
    if unmatched_units:
        shown = ', '.join(sorted(unmatched_units)[:8])
        warnings.append(
            f'These units are passed through exactly as the document wrote '
            f'them and may not match your unit list: {shown}.'
        )

    lump_sums = sum(1 for row in rows if row['assumed_lump_sum'])
    if lump_sums:
        warnings.append(
            f'{lump_sums} line(s) had an amount but no quantity or rate, so '
            f'they are set to quantity 1 at the full amount. Check those.'
        )
    return rows, warnings


#: The keys ERP's bulk spec reads. Everything else on a row is for the review
#: screen and is dropped before the rows are sent -- the spec's parser ignores
#: unknown keys, but sending review metadata would put `flag` in an audit log
#: of what was imported, which is not what it means.
ERP_KEYS = (
    'boq_header_code', 'work_breakdown_code', 'reference_to_client_BOQ',
    'item_name', 'description', 'unit_code', 'quantity', 'rate',
    'estimated_cost',
)


def to_erp_rows(rows, boq_header_code):
    """Just the fields ERP's spec reads, for the rows a person approved."""
    payload = []
    for row in rows:
        entry = {key: row.get(key, '') for key in ERP_KEYS if key in row}
        entry['boq_header_code'] = boq_header_code
        payload.append(entry)
    return payload
