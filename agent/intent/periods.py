"""Turning a period the model *named* into dates, in Python.

"Python computes dates, deltas, rankings; the model never does arithmetic or
picks scope" is a project-wide rule, and this is where it applies to time. A
model is asked for a symbolic ``kind`` -- ``yesterday``, ``last_month``,
``q2``, and so on -- never a date range, because a model's arithmetic on
dates is the kind of wrong that reads as right: fluent, plausible, and off by
a day or a month often enough to matter. :func:`resolve` takes the kind, does
the arithmetic once here, and returns the range.

This runs at **every** tier, including minimal -- it is not gated behind the
interpreter (:mod:`agent.intent.interpreter`), because a 3B model asked
"what were yesterday's numbers" also needs "yesterday" turned into a real
date, and the lexical router path has no other way to get one.

"Today" is the company's timezone, matching
:func:`agent.identity._today_line` -- there is one timezone in this system,
not one per user, so there is one place either of them needs to read it.
"""
import calendar
from dataclasses import dataclass
from datetime import date, timedelta

KINDS = frozenset({
    'today', 'yesterday',
    'this_week', 'last_week',
    'this_month', 'last_month',
    'this_quarter', 'last_quarter', 'q1', 'q2', 'q3', 'q4',
    'this_year', 'last_year',
})

COMPARISONS = frozenset({'previous_period', 'same_period_last_year'})

#: Periods only the ledger tool accepts, on top of :data:`KINDS`. Kept out of
#: it deliberately: a fiscal year has no dates this service can work out. It
#: runs July to June for most companies here and January to December for
#: others, and which is a row in ERP's ``FiscalYear`` table -- so these are
#: never passed to :func:`resolve`, only to :func:`fiscal_selector`.
FISCAL_KINDS = frozenset({'this_fiscal_year', 'last_fiscal_year'})

_FISCAL_SELECTORS = {
    'this_fiscal_year': 'current', 'this_year': 'current',
    'last_fiscal_year': 'previous', 'last_year': 'previous',
}


@dataclass(frozen=True)
class PeriodRange:
    """A resolved period, and its comparison range if one was asked for."""

    kind: str
    start: date
    end: date
    label: str
    compare_start: date = None
    compare_end: date = None
    compare_label: str = ''

    @property
    def has_comparison(self):
        return self.compare_start is not None


def _week_start(day):
    """Monday, the ISO week start."""
    return day - timedelta(days=day.weekday())


def _month_bounds(year, month):
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, 1), date(year, month, last_day)


def _quarter_bounds(year, quarter):
    first_month = (quarter - 1) * 3 + 1
    start = date(year, first_month, 1)
    end_month = first_month + 2
    end = date(year, end_month, calendar.monthrange(year, end_month)[1])
    return start, end


def _quarter_of(day):
    return (day.month - 1) // 3 + 1


def _bounds_for_kind(kind, today):
    if kind == 'today':
        return today, today, 'today'
    if kind == 'yesterday':
        day = today - timedelta(days=1)
        return day, day, 'yesterday'

    if kind == 'this_week':
        start = _week_start(today)
        return start, start + timedelta(days=6), 'this week'
    if kind == 'last_week':
        start = _week_start(today) - timedelta(days=7)
        return start, start + timedelta(days=6), 'last week'

    if kind == 'this_month':
        start, end = _month_bounds(today.year, today.month)
        return start, end, 'this month'
    if kind == 'last_month':
        year, month = (today.year - 1, 12) if today.month == 1 else (today.year, today.month - 1)
        start, end = _month_bounds(year, month)
        return start, end, 'last month'

    if kind in ('this_quarter', 'q1', 'q2', 'q3', 'q4'):
        quarter = _quarter_of(today) if kind == 'this_quarter' else int(kind[1])
        start, end = _quarter_bounds(today.year, quarter)
        return start, end, f'Q{quarter} {today.year}'
    if kind == 'last_quarter':
        quarter, year = _quarter_of(today) - 1, today.year
        if quarter == 0:
            quarter, year = 4, year - 1
        start, end = _quarter_bounds(year, quarter)
        return start, end, f'Q{quarter} {year}'

    if kind == 'this_year':
        return date(today.year, 1, 1), date(today.year, 12, 31), str(today.year)
    if kind == 'last_year':
        return date(today.year - 1, 1, 1), date(today.year - 1, 12, 31), str(today.year - 1)

    raise ValueError(f'Unknown period kind: {kind!r}')


def _comparison_bounds(start, end, compare_to):
    span = (end - start).days + 1
    if compare_to == 'previous_period':
        compare_end = start - timedelta(days=1)
        compare_start = compare_end - timedelta(days=span - 1)
        return compare_start, compare_end, 'the previous period'
    if compare_to == 'same_period_last_year':
        try:
            compare_start = start.replace(year=start.year - 1)
            compare_end = end.replace(year=end.year - 1)
        except ValueError:
            # 29 Feb with no equivalent a year earlier -- shift back a day
            # rather than raise, since "the same days last year" is still a
            # sound answer to give.
            compare_start = start.replace(year=start.year - 1, day=28)
            compare_end = end.replace(year=end.year - 1, day=28)
        return compare_start, compare_end, 'the same period last year'
    return None, None, ''


def fiscal_selector(kind):
    """The ``fy=`` value ERP resolves a year-sized period from, or ``None``.

    For the ledger, "this year" IS the fiscal year -- nobody asking for this
    year's profit means January to December when the books run July to June
    -- so ``this_year`` and ``last_year`` map here too. A caller that wants
    calendar dates (every HRM dataset does) keeps calling :func:`resolve`,
    which is unchanged. ERP states the dates it used, so the reply can.
    """
    return _FISCAL_SELECTORS.get(kind)


def resolve(kind, today, compare_to=None):
    """The date range a symbolic period kind means, as of ``today``.

    Raises :class:`ValueError` for a kind outside :data:`KINDS` or a
    ``compare_to`` outside :data:`COMPARISONS` -- callers sit downstream of
    :class:`~agent.intent.spec.RequestSpec`, which has already dropped
    anything not in these sets, so reaching this function with a bad value is
    a caller bug, not user input to absorb quietly.
    """
    if kind not in KINDS:
        raise ValueError(f'Unknown period kind: {kind!r}')
    if compare_to is not None and compare_to not in COMPARISONS:
        raise ValueError(f'Unknown comparison: {compare_to!r}')

    start, end, label = _bounds_for_kind(kind, today)
    compare_start = compare_end = None
    compare_label = ''
    if compare_to:
        compare_start, compare_end, compare_label = _comparison_bounds(start, end, compare_to)

    return PeriodRange(
        kind=kind, start=start, end=end, label=label,
        compare_start=compare_start, compare_end=compare_end,
        compare_label=compare_label,
    )
