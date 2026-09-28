"""Checking what was read against itself.

This is the most important module in the package and the cheapest. Everything
else is plumbing around a language model; this is the part that decides whether
its output can be believed.

**The idea.** A BOQ line carries three numbers that are not independent:
quantity, rate, and amount. A model transcribing a scanned table reads each of
them separately, so `quantity x rate == amount` is a statement about *three
separate acts of reading*. When it holds, all three were almost certainly read
correctly -- a misread digit would have to be matched by two compensating
misreads to survive. When it fails, at least one is wrong and we know to ask.

That is a genuinely strong check and it costs nothing. It is available because
of an accident of what BOQs are: priced documents restate their own arithmetic.

**What it must never do is repair.** The tempting move, when `873.34 x 4728.82`
comes to 4,129,867.66 and the document says 4,129,867.55, is to write the
computed figure down and move on. That silently replaces what the document says
with what we think it should say -- in a contract document, on a number
somebody will be paid against. So a mismatch is *flagged*, both figures are
kept, and a person decides.

**The tolerance is derived from the document, not guessed.** The first version
used a near-exact relative tolerance and flagged two of the first three real
lines it saw. It was not wrong about the arithmetic -- it was wrong about the
document. From `BOQ (1).pdf`, Bill-01:

    4.07.01.03.02   873.34 x 4,728.82  = 4,129,867.6588   states 4,129,867.66
    4.07.01.03.04 1,210.69 x 7,604.17  = 9,206,292.58     states 9,206,315.39
    4.07.05       1,235.87 x 17,430.89 = 21,542,314.02    states 21,542,251.65
    3.11.06          39.396 x 3,595.00 =       141,628.62 states       141,627.08

None of those is an error. A BOQ **prints quantities and rates rounded for
display and computes amounts from the unrounded values**: 141,627.08 / 3,595 is
39.39558, printed as 39.396. So `printed quantity x printed rate` can never
reproduce the stated amount exactly, and the gap grows with the figures.

A flat tolerance cannot separate that from a real misreading -- the four gaps
above span 0.001 to 62 taka, and picking a number that clears 62 would wave
through a misread digit on a small line. But the document states its own
precision: a quantity printed to three decimals is saying it is within
0.0005 of the truth. So the tolerance is *computed* per row, by propagating
those rounding intervals through the multiplication:

    budget = |rate| x ulp(quantity)/2
           + |quantity| x ulp(rate)/2
           + ulp(amount)/2

On the four lines above that gives budgets of 28.02, 44.08, 93.34 and 2.00
against gaps of 0.001, 22.81, 62.37 and 1.54 -- every one inside its own
budget, with no shared fudge factor. And it stays sharp: the same line with
4,728.82 misread as 4,723.82 is out by 4,366.70 against a budget of 27.99,
which is caught by a factor of 156.

That is the whole advantage. A fixed tolerance has to be loose enough for the
worst row in the document, and is therefore far too loose for every other row.
This one is exactly as tight as each row's own printed precision allows.

The other consequence of the rounding: `computed_amount` is **never** written
back over a stated amount that passed. The document's figure is the contractual
one; ours is a check on it, and is less precise than the document's own.
"""
import logging
from decimal import Decimal, InvalidOperation

logger = logging.getLogger('nexora_ai.agent')

#: Flags a row carries. Kept as constants because the frontend groups on them
#: and a typo would silently produce an empty group rather than an error.
OK = 'ok'
#: quantity x rate does not equal the stated amount.
AMOUNT_MISMATCH = 'amount_mismatch'
#: Priced, but one of the three numbers is missing, so nothing can be checked.
UNVERIFIED = 'unverified'
#: No rate at all. Normal -- an unpriced BOQ -- and not a fault.
NO_RATE = 'no_rate'
#: Section subtotal or grand total disagrees with the lines under it.
TOTAL_MISMATCH = 'total_mismatch'

#: Fallback tolerance, for the two comparisons that have no printed precision
#: to work from: a figure that arrived as a bare number rather than as text, and
#: the absolute floor under very small values.
FALLBACK_ABSOLUTE = Decimal('0.01')


def to_decimal(value):
    """A Decimal, or ``None``.

    Handles what a model actually emits from a Bangladeshi BOQ: grouped digits
    (``1,235.87``), a currency prefix (``Tk. 4,728.82``, ``\u09f3 500``), a
    trailing dash for nil, and the empty cell. Returns ``None`` rather than
    zero for anything unreadable -- zero is a rate somebody could be paid
    against, and "I could not read this" must not become it.
    """
    if value is None:
        return None
    if isinstance(value, Decimal):
        return value
    if isinstance(value, (int, float)):
        return Decimal(str(value))

    text = str(value).strip()
    if not text or text in {'-', '--', '\u2014', 'N/A', 'n/a'}:
        return None

    cleaned = (
        text.replace(',', '')
            .replace('\u09f3', '')
            .replace('Tk.', '').replace('Tk', '')
            .replace('BDT', '')
            .strip()
    )
    # Accounting negatives: (1,234.00)
    negative = cleaned.startswith('(') and cleaned.endswith(')')
    if negative:
        cleaned = cleaned[1:-1].strip()

    try:
        amount = Decimal(cleaned)
    except InvalidOperation:
        return None
    return -amount if negative else amount


def decimals(value):
    """How many decimal places this figure was **printed** to.

    The point is that it is read off the text, not off the parsed number:
    ``'39.396'`` is a claim that the true value is within 0.0005, and
    ``Decimal('39.396')`` has thrown that claim away. A value that never was
    text -- a float from a spreadsheet cell -- has no such claim to make, and
    returns ``None``.
    """
    if value is None:
        return None
    if isinstance(value, float):
        return None
    text = str(value).replace(',', '').strip()
    if not text or '.' not in text:
        # An integer as printed. '49' is exact; treat it as such.
        return 0 if text.lstrip('-').isdigit() else None
    fraction = text.split('.', 1)[1]
    digits = ''.join(ch for ch in fraction if ch.isdigit())
    return len(digits) if digits else None


def half_ulp(value):
    """Half the last printed place -- how far this figure may be from the truth."""
    places = decimals(value)
    if places is None:
        return None
    return Decimal('0.5') * (Decimal(10) ** -places)


def product_tolerance(quantity_text, rate_text, amount_text):
    """How far ``quantity x rate`` may legitimately sit from ``amount``.

    Standard propagation of the printed rounding intervals through a product,
    dropping the second-order term (the product of two half-ulps), which is
    negligible at any scale a BOQ uses.

    Returns ``None`` when no figure carries printed precision, and the caller
    falls back to :data:`FALLBACK_ABSOLUTE`.
    """
    quantity, rate = to_decimal(quantity_text), to_decimal(rate_text)
    if quantity is None or rate is None:
        return None

    quantity_slack = half_ulp(quantity_text)
    rate_slack = half_ulp(rate_text)
    amount_slack = half_ulp(amount_text)
    if quantity_slack is None and rate_slack is None and amount_slack is None:
        return None

    budget = Decimal('0')
    if quantity_slack is not None:
        budget += abs(rate) * quantity_slack
    if rate_slack is not None:
        budget += abs(quantity) * rate_slack
    if amount_slack is not None:
        budget += amount_slack
    return budget


def close_enough(left, right, budget=None):
    """Are these the same number, allowing for how they were printed?

    ``budget`` is what :func:`product_tolerance` worked out for this particular
    comparison. Without one -- comparing two totals, say -- it falls back to a
    small absolute tolerance, which is right for figures of similar magnitude
    and is only ever used where the precision-derived budget is unavailable.
    """
    if left is None or right is None:
        return False
    difference = abs(left - right)
    if difference == 0:
        return True
    if budget is None:
        budget = FALLBACK_ABSOLUTE
    return difference <= budget


def check_row(row):
    """``(flag, note, computed)`` for one extracted row.

    ``row`` is the extractor's schema: ``quantity``, ``rate``, ``amount``.
    Never mutates the row -- what the document said stays what the document
    said.
    """
    quantity = to_decimal(row.get('quantity'))
    rate = to_decimal(row.get('rate'))
    amount = to_decimal(row.get('amount'))

    if rate is None and amount is None:
        # An unpriced BOQ. The client has not priced it yet; that is a thing
        # that happens and is not a fault in the reading.
        return NO_RATE, '', None

    if quantity is None or rate is None:
        return UNVERIFIED, (
            'Could not check this line: it has an amount but not both a '
            'quantity and a rate.'
        ), None

    computed = quantity * rate

    if amount is None:
        # Derivable, and ERP derives it the same way -- the BOQ item serializer
        # computes estimated_cost from quantity x rate when it is left blank.
        # So this is not a repair, it is the same rule applied earlier.
        return OK, '', computed

    budget = product_tolerance(row.get('quantity'), row.get('rate'), row.get('amount'))
    if close_enough(computed, amount, budget):
        # The document's figure is kept, never ours. It was computed from
        # unrounded inputs we do not have, so it is the *more* precise of the
        # two as well as the contractual one.
        return OK, '', amount

    return AMOUNT_MISMATCH, (
        f'The document says {amount:,}, but {quantity:,} x {rate:,} is '
        f'{computed.quantize(Decimal("0.01")):,}.'
    ), None


def check_rows(rows):
    """Flag every row in place-ish: returns a new list, leaves the input alone.

    Each returned row gains ``flag``, ``flag_note`` and ``computed_amount``.
    The originals are copied rather than mutated so a caller can always show
    what was read beside what was checked.
    """
    checked = []
    for row in rows:
        flag, note, computed = check_row(row)
        entry = dict(row)
        entry['flag'] = flag
        entry['flag_note'] = note
        entry['computed_amount'] = str(computed) if computed is not None else None
        checked.append(entry)
    return checked


def summarise(rows):
    """What the whole document came to, and how much of it can be trusted.

    ``total`` deliberately counts only rows that passed the check. A total that
    silently included a line we know is misread would be the most dangerous
    number this system produces: confident, specific, and wrong by whatever the
    misread digit was worth.
    """
    total = Decimal('0')
    counts = {OK: 0, AMOUNT_MISMATCH: 0, UNVERIFIED: 0, NO_RATE: 0}

    for row in rows:
        flag = row.get('flag', UNVERIFIED)
        counts[flag] = counts.get(flag, 0) + 1
        if flag != OK:
            continue
        amount = to_decimal(row.get('computed_amount') or row.get('amount'))
        if amount is not None:
            total += amount

    return {
        'line_count': len(rows),
        'total': str(total.quantize(Decimal('0.01'))),
        'counts': counts,
        'needs_review': counts.get(AMOUNT_MISMATCH, 0) + counts.get(UNVERIFIED, 0),
        'unpriced': counts.get(NO_RATE, 0),
    }


def check_against_stated_total(rows, stated_total):
    """Compare the lines to a total the document printed for itself.

    A BOQ's summary page is a second, independent statement of the same figure,
    so agreement is real evidence that whole *pages* were not missed -- which
    is the one error per-row checking cannot see. A row that was never read
    breaks no row-level rule.

    Returns ``None`` when there is nothing to compare, otherwise a dict the
    caller can put in front of a person. Never "corrects" either figure.
    """
    stated = to_decimal(stated_total)
    if stated is None:
        return None

    computed = to_decimal(summarise(rows)['total'])
    # Every line contributed its own rounding slack to this sum, so the total's
    # budget is theirs added up. Without this a forty-line bill fails against
    # its own printed total purely through accumulated display rounding.
    budget = sum(
        (product_tolerance(row.get('quantity'), row.get('rate'), row.get('amount'))
         or FALLBACK_ABSOLUTE)
        for row in rows
        if row.get('flag') == OK
    ) or FALLBACK_ABSOLUTE
    budget += half_ulp(stated_total) or FALLBACK_ABSOLUTE

    if close_enough(computed, stated, budget):
        return {
            'flag': OK,
            'stated': str(stated),
            'computed': str(computed),
            'note': '',
        }

    difference = (computed or Decimal('0')) - stated
    return {
        'flag': TOTAL_MISMATCH,
        'stated': str(stated),
        'computed': str(computed),
        'note': (
            f'The lines read come to {computed:,}, but the document states '
            f'{stated:,} — a difference of {difference:,}. Either a line was '
            f'missed or one was misread.'
        ),
    }
