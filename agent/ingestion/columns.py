"""Working out which column is which, in a table that already has cells.

A BOQ in Excel or Word needs no transcription -- the cells are separate and
exact. All that is missing is which column holds the rate and which holds the
amount, and that is a header-matching problem, not a reading problem. Doing it
here rather than with a model keeps a spreadsheet free to import and, more
importantly, keeps it *exact*: a model asked to read numbers it did not need to
read is a chance to change one.

Headers vary a lot and the words are predictable, so this is a synonym table
plus a positional fallback. When it fails it says so, and the caller can fall
back to the model -- see `prompts.table_instruction`.
"""
import logging
import re

logger = logging.getLogger('nexora_ai.agent')

#: Header words that identify a column, most specific first within each field.
#: Lowercased and stripped of punctuation before matching.
HEADERS = {
    'sl_no': ('sl no', 'sl', 'si no', 'si', 'serial', 'sr no', 'sn', 'no'),
    'item_code': ('item code', 'code', 'item no', 'ref', 'reference',
                  'boq ref', 'client boq', 'item ref'),
    'description': ('description of item', 'description', 'particulars',
                    'item description', 'work description', 'item', 'work'),
    'unit': ('unit', 'uom', 'units', 'measure'),
    'quantity': ('quantity', 'qty', 'quantum', 'nos'),
    'rate': ('rate', 'unit rate', 'unit price', 'price', 'rate in tk',
             'rate tk'),
    'amount': ('amount', 'amount in tk', 'total', 'value', 'total amount',
               'amount tk'),
}

#: Fields a row is useless without. A table that cannot offer these is not a
#: BOQ table, whatever its headers say.
REQUIRED = ('description',)

_PUNCT = re.compile(r'[^a-z0-9 ]+')


def _normalise(text):
    return _PUNCT.sub(' ', str(text or '').lower()).strip()


def _score_header(cell):
    """``(field, specificity)`` for a header cell, or ``None``.

    Specificity is the length of the matched synonym, so "unit rate" beats
    "unit" for a column headed *Unit Rate* -- which otherwise becomes the UoM
    column and puts a rate where a unit symbol belongs.
    """
    text = _normalise(cell)
    if not text:
        return None
    best = None
    for field, synonyms in HEADERS.items():
        for synonym in synonyms:
            if text == synonym or text.startswith(synonym + ' ') or text.endswith(' ' + synonym):
                if best is None or len(synonym) > best[1]:
                    best = (field, len(synonym))
    return best


def find_header_row(rows, look_at=12):
    """``(index, {field: column})`` for the header row, or ``(None, {})``.

    Scans the first few rows rather than assuming row 0: a real BOQ sheet opens
    with a project name, a blank line and a bill title before the table starts.
    The best row wins, where "best" is how many distinct fields it identifies.
    """
    best_index, best_columns = None, {}

    for index, row in enumerate(rows[:look_at]):
        columns = {}
        for position, cell in enumerate(row):
            scored = _score_header(cell)
            if scored is None:
                continue
            field, specificity = scored
            # First column wins a tie, except a more specific match displaces
            # a vaguer one -- "Amount" and "Amount in Tk." both appear.
            if field not in columns or specificity > columns[field][1]:
                columns[field] = (position, specificity)
        if len(columns) > len(best_columns):
            best_index, best_columns = index, columns

    if best_index is None or not all(field in best_columns for field in REQUIRED):
        return None, {}
    return best_index, {field: position for field, (position, _) in best_columns.items()}


def rows_from_table(rows, title=''):
    """``(items, warning)`` -- BOQ rows read straight out of a cell table.

    Rows below the header that carry no description are dropped: in a real
    sheet those are blank spacers, section headings and the subtotal line, and
    none of them is an item.
    """
    header_index, columns = find_header_row(rows)
    if header_index is None:
        return [], (
            f'Could not tell which column is which in "{title}" — no header '
            f'row with a Description column was found, so it was skipped.'
        )

    def cell(row, field):
        position = columns.get(field)
        if position is None or position >= len(row):
            return None
        value = row[position]
        return value if (value is not None and str(value).strip()) else None

    items = []
    for row in rows[header_index + 1:]:
        description = cell(row, 'description')
        if not description:
            continue
        items.append({
            'sl_no': cell(row, 'sl_no'),
            'item_code': cell(row, 'item_code'),
            'parent_code': None,
            'description': str(description).strip(),
            'unit': cell(row, 'unit'),
            'quantity': cell(row, 'quantity'),
            'rate': cell(row, 'rate'),
            'amount': cell(row, 'amount'),
        })

    missing = [f for f in ('quantity', 'rate', 'unit') if f not in columns]
    warning = ''
    if missing:
        warning = (
            f'"{title}" has no {", ".join(missing)} column, so those are blank '
            f'on every row from it.'
        )
    return items, warning
