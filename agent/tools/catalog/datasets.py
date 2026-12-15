"""Governed dataset queries -- period analytics HRM already computes.

Phase 3's rollout: HRM's ``hr.attendance_summary``, ``hr.attendance_series``,
``hr.attendance_breakdown``, ``hr.workforce_summary``,
``hr.workforce_breakdown``, ``hr.headcount_series``, ``hr.leave_summary``,
``payroll.summary``, ``payroll.periods``, ``payroll.deductions``,
``payroll.exceptions``, ``payroll.forecast``, ``payroll.comparison`` and
``payroll.disbursement`` providers, reached through the new ``ai_access``
app (HRM repo) rather than a bespoke endpoint. ``hr.leave_summary`` is a
snapshot, not a period dataset --
see its formatter's docstring -- and its ``pending_people`` rows have already
had ``can_act``/``approval_id``/``actions`` stripped by
``LeaveSummaryProvider.ai_strip`` before this tool ever sees them, so a
read-only query never implies a write affordance.
Nothing here computes a rate, a headcount or a ranking -- HRM's
``dashboard.core`` does, the same code path that builds the figure a person
sees on the dashboard, and this tool only asks for it, formats it, and totals
nothing itself.

One tool, not one per dataset. ``_DATASETS`` maps the name a model may use to
the ``ai_access`` dataset key HRM will accept, and ``_FORMATTERS`` maps it to
the function that turns that provider's particular shape (a totals dict, a
list of buckets, a list of ranked rows) into a short piece of text. A
provider becoming AI-visible (declaring ``ai_summary``, see
``dashboard/core/provider.py``) is a new line in both dicts, not a new tool.

``period`` is a *kind* the model names -- ``this_month``, ``last_quarter`` --
never a date range: see :mod:`agent.intent.periods`'s module docstring for
why a model is never asked to do date arithmetic. ``group_by`` only means
anything for the two ``*_breakdown`` datasets, and its valid choices differ
between them (``_GROUP_BY_CHOICES`` is keyed by dataset) -- HRM's own
provider reads it as ``?by=`` off the request untouched either way, see
``ai_access/views.py``'s docstring for why nothing has to relay it specially.

``compare`` (``previous_period`` or ``same_period_last_year``) makes a
*second* call to the same endpoint, for :func:`agent.intent.periods.resolve`'s
own ``compare_start``/``compare_end`` -- never a server-side flag. HRM's
``ai_access`` has no comparison logic of its own and does not need any: the
date arithmetic for "the same length of time immediately before this one" or
"the same dates last year" already lives in exactly one place
(:mod:`agent.intent.periods`), and asking HRM to duplicate it would be a
second implementation of the one thing this project's own rule says belongs
in one place. Only the two summaries and the two breakdowns support it -- a
trend compared against another trend has no single-line delta to report, so
neither ``*_series`` dataset accepts it, refusing outright rather than
returning something nobody asked to read.
"""
import logging
from datetime import date

from django.utils.dateparse import parse_datetime

from ...evidence import compute, reuse
from ...evidence.record import EvidenceRecord
from ...intent import periods
from ..registry import Scope, ToolSpec, register_tool
from ..results import empty, invalid, ok, unavailable
from . import _company
from ._erp_http import money
from ._http import get

logger = logging.getLogger('nexora_ai.agent')

#: Name the model uses -> the dataset key ``ai_access`` will accept. Grows by
#: one line per provider that declares ``ai_summary``.
_DATASETS = {
    'my_attendance': 'me.attendance',
    'my_payslips': 'me.payslips',
    'my_pay_forecast': 'me.pay_forecast',
    'attendance_summary': 'hr.attendance_summary',
    'attendance_series': 'hr.attendance_series',
    'attendance_breakdown': 'hr.attendance_breakdown',
    'workforce_summary': 'hr.workforce_summary',
    'workforce_breakdown': 'hr.workforce_breakdown',
    'headcount_series': 'hr.headcount_series',
    'leave_summary': 'hr.leave_summary',
    'payroll_summary': 'payroll.summary',
    'payroll_periods': 'payroll.periods',
    'payroll_deductions': 'payroll.deductions',
    'payroll_exceptions': 'payroll.exceptions',
    'payroll_forecast': 'payroll.forecast',
    'payroll_comparison': 'payroll.comparison',
    'payroll_disbursement': 'payroll.disbursement',
}

#: Mirrors each ``*BreakdownProvider.dimension()``'s own choices
#: (``dashboard/providers/workforce.py``, HRM repo) -- checked here too so a
#: bad value is refused before any call is made, not after a 400 round trip.
#: Only datasets with a ``by`` dimension appear here; a dataset absent from
#: this dict is the signal that ``group_by`` is not applicable to it.
_GROUP_BY_CHOICES = {
    'attendance_breakdown': ('department', 'location'),
    'workforce_breakdown': ('department', 'location', 'designation', 'status',
                             'gender', 'age_band', 'tenure_band'),
}

#: `payroll_disbursement`'s `runs` list is the one unbounded list in this
#: rollout -- HRM's own `build()` does not cap it. Capped here rather than
#: asking HRM to change a shape the dashboard's own table relies on.
_AWAITING_LIMIT = 10


def _format_my_attendance(range_, data):
    """The caller's own attendance -- same `totals` shape `_format_summary`
    reads (`MyAttendanceProvider.build()`, HRM repo, reuses the identical
    `window.serialize()` `AttendanceSummaryProvider` does), but written as
    "your" rather than "the population's". This is a dedicated formatter
    rather than a reuse of `_format_summary` for exactly that reason: a real
    conversation asked "tell me about my attendance" and the reply came back
    scoped to 19 locations -- correct for `attendance_summary`, and not what
    was asked. Reusing that formatter's wording here would leave the fix half
    done: the right dataset called, the wrong pronoun in the reply.
    """
    totals = data.get('totals') or {}
    if not totals:
        return None

    text = (
        f"Your attendance for {range_.label} — "
        f"{totals.get('rate_display') or 'rate not available'}, "
        f"{totals.get('present', 0)} present-days of "
        f"{totals.get('working_days', 0)} owed, "
        f"{totals.get('absent', 0)} absent-days, "
        f"{totals.get('late', 0)} late, {totals.get('on_leave', 0)} on leave."
    )
    return text, {'period': range_.label, 'totals': totals}


def _taka(value):
    """HRM's money string (``879054.00``) the way a person reads it:
    ``879,054.00`` -- the same form the ERP tools print. Formatted here, not
    left to the model."""
    return money(value or 0, fallback=str(value))


def _format_my_payslips(range_, data):
    """The caller's own payslip history -- the most recent statement on
    file, not a period the model chose. `MyPayslipsProvider.build()` (HRM
    repo) takes no date range at all -- every payslip that exists, newest
    first, always -- so there is no `date_from`/`date_to` this could match a
    period against even if it tried; `range_` is accepted only to match
    every other formatter's signature and is unused, the same shape
    `payroll_periods` already has for a fixed trailing list. Reporting the
    most recent one is the useful default; a specific past period is a real,
    known gap -- see the tool description's own note.
    """
    periods = data.get('periods') or []
    if not periods:
        return None

    latest = periods[0]
    status = 'paid' if latest.get('is_paid') else 'calculated, not yet paid'
    text = (
        f"Your most recent payslip — {latest.get('period_name')} "
        f"({latest.get('from')} to {latest.get('to')}): net pay "
        f"{_taka(latest.get('net_salary'))} ({status}). "
        f"{len(periods)} payslip(s) are available to download from Nexora "
        f"under Payroll -> My Payslips."
    )
    return text, {'count': len(periods), 'latest': latest}


def _format_my_pay_forecast(range_, data):
    """The caller's own attendance-priced pay estimate for the pay period
    covering today -- `MyPayForecastProvider` (HRM repo) has no `ai_params`
    either, so `range_` (like `_format_my_payslips` above) is unused; HRM
    always resolves the period itself from `context.as_of` (today), the same
    "snapshot, not a caller-chosen period" shape `payroll_forecast` already
    has. `has_forecast=False` is a real, common state -- no salary structure
    yet, or no pay period open -- not a data-absence case the generic empty
    reply should swallow: `data['reason']` is the actual, specific answer,
    so it is returned as the reply text itself rather than falling through
    to `query_dataset`'s "No my_pay_forecast data for ..." fallback.
    """
    if not data.get('has_forecast'):
        return (data.get('reason') or 'No pay forecast is available right now.',
                {'has_forecast': False})

    pay_period = data.get('pay_period') or {}
    recoveries = data.get('upcoming_recoveries') or {}
    excludes = data.get('excludes') or []
    if data.get('mode') == 'ACTUAL':
        # The period's payroll is approved or paid: these are the payslip's own
        # figures, not an estimate, and must not be described as one.
        state = (data.get('statement') or {}).get('state')
        verb = 'was paid' if state == 'PAID' else 'is approved at'
        text = (
            f"Your salary for {pay_period.get('name', 'the current pay period')} "
            f"{verb} {_taka(data.get('net'))} net "
            f"(gross {_taka(data.get('gross_pay'))}, tax "
            f"{_taka((data.get('tax') or {}).get('paid'))}, "
            f"{_taka(recoveries.get('total'))} in loan/advance recoveries)."
        )
        return text, {
            'pay_period': pay_period, 'state': state, 'net': data.get('net'),
            'gross_pay': data.get('gross_pay'), 'tax': data.get('tax'),
            'upcoming_recoveries': recoveries,
        }
    text = (
        f"Your pay forecast for {pay_period.get('name', 'the current pay period')} "
        f"— an estimated {_taka(data.get('projected_before_tax'))} before tax "
        f"(gross {_taka(data.get('gross'))} minus "
        f"{_taka(data.get('attendance_deduction_total'))} in attendance "
        f"deductions and {_taka(recoveries.get('total'))} in loan/advance "
        f"recoveries this period). This excludes "
        f"{', '.join(e.replace('_', ' ') for e in excludes) or 'nothing else'} "
        f"-- your payslip is the final figure."
    )
    return text, {
        'pay_period': pay_period, 'gross': data.get('gross'),
        'daily_wage': data.get('daily_wage'),
        'attendance_deduction_total': data.get('attendance_deduction_total'),
        'upcoming_recoveries': recoveries,
        'projected_before_tax': data.get('projected_before_tax'),
    }


def _format_summary(range_, data):
    totals = data.get('totals') or {}
    if not totals:
        return None

    coverage = totals.get('coverage')
    coverage_note = (
        f" Coverage: {coverage:.0f}% of the period recorded."
        if coverage is not None else ''
    )
    if (data.get('data_quality') or {}).get('coverage_is_low'):
        coverage_note += (
            " This is built from very little recorded data -- say so rather "
            "than presenting the rate as reliable."
        )

    text = (
        f"Attendance summary for {range_.label} — "
        f"{totals.get('rate_display') or 'rate not available'}, "
        f"{totals.get('present', 0)} present-days of "
        f"{totals.get('working_days', 0)} owed, "
        f"{totals.get('absent', 0)} absent-days, "
        f"{totals.get('late', 0)} late, {totals.get('on_leave', 0)} on leave."
        f"{coverage_note}"
    )
    return text, {'period': range_.label, 'totals': totals}


def _format_series(range_, data):
    points = data.get('points') or []
    if not points:
        return None

    lines = []
    for point in points:
        rate = point.get('rate')
        rate_text = f"{rate:.0f}%" if rate is not None else 'no rate'
        lines.append(
            f"- {point.get('bucket')}: {rate_text} "
            f"({point.get('present', 0)} present, {point.get('absent', 0)} absent)"
        )

    text = (
        f"Attendance trend for {range_.label}, by "
        f"{data.get('granularity', 'period')}:\n" + '\n'.join(lines)
    )
    return text, {'granularity': data.get('granularity'), 'points': points}


def _format_breakdown(range_, data):
    rows = data.get('rows') or []
    if not rows:
        return None

    by = data.get('by', 'group')
    lines = [
        f"- {row.get('key')}: {row.get('rate_display') or 'no rate'} "
        f"({row.get('absent', 0)} absent, {row.get('unrecorded_days', 0)} unrecorded)"
        for row in rows
    ]
    text = f"Attendance by {by} for {range_.label}, worst first:\n" + '\n'.join(lines)
    return text, {'by': by, 'rows': rows}


def _format_workforce_summary(range_, data):
    headcount = data.get('headcount') or {}
    movement = data.get('movement') or {}
    if not headcount:
        return None

    net = movement.get('net', 0)
    text = (
        f"Workforce summary for {range_.label} — {headcount.get('employed', 0)} "
        f"employed, {headcount.get('departed', 0)} departed (on file); "
        f"{movement.get('joiners', 0)} joined and {movement.get('leavers', 0)} "
        f"left this period, net {'+' if net > 0 else ''}{net}."
    )
    return text, {'period': range_.label, 'headcount': headcount, 'movement': movement}


def _format_workforce_breakdown(range_, data):
    rows = data.get('rows') or []
    if not rows:
        return None

    by = data.get('by', 'group')
    total = data.get('total', 0)
    lines = [f"- {row.get('key')}: {row.get('value', 0)}" for row in rows]
    text = (
        f"Headcount by {by} as of {range_.label} ({total} total):\n"
        + '\n'.join(lines)
    )
    return text, {'by': by, 'rows': rows, 'total': total}


def _format_headcount_series(range_, data):
    points = data.get('points') or []
    if not points:
        return None

    lines = [
        f"- {point.get('bucket')}: {point.get('headcount', 0)} headcount "
        f"({point.get('joiners', 0)} joined, {point.get('leavers', 0)} left)"
        for point in points
    ]
    text = (
        f"Headcount trend for {range_.label}, by "
        f"{data.get('granularity', 'period')}:\n" + '\n'.join(lines)
    )
    return text, {'granularity': data.get('granularity'), 'points': points}


def _format_leave_summary(range_, data):
    """No `range_.label` in the text -- this is an as-of-today snapshot, not
    a period range (`LeaveSummaryProvider` has no `ai_params`), so the
    model's `period` argument is resolved but unused: HRM ignores the
    `date_from`/`date_to` this tool still sends, and `as_of` defaults to
    today server-side either way. `pending_people` here has already been
    through `LeaveSummaryProvider.ai_strip` (HRM `ai_access/views.py`) --
    `can_act`/`approval_id`/`actions` never reach this formatter."""
    if not data:
        return None

    as_of = data.get('as_of') or 'today'
    text = (
        f"Leave summary as of {as_of} — "
        f"{data.get('on_leave_today', 0)} on approved leave, "
        f"{data.get('pending_requests', 0)} pending requests, "
        f"{data.get('absent_today_count', 0)} absent with nothing on file."
    )

    pending = data.get('pending_people') or []
    if pending:
        lines = [
            f"- {row.get('name')} ({row.get('department')}): "
            f"{row.get('from')} to {row.get('to')}, "
            f"starts in {row.get('starts_in_days')} day(s)"
            for row in pending
        ]
        text += '\nPending:\n' + '\n'.join(lines)

    return text, {
        'as_of': as_of,
        'on_leave_today': data.get('on_leave_today'),
        'pending_requests': data.get('pending_requests'),
        'absent_today_count': data.get('absent_today_count'),
        'pending_people': pending,
    }


def _format_payroll_summary(range_, data):
    """No `range_.label` in the text -- this is one pay period, not a date
    range (`PayrollSummaryProvider` has no `ai_params`), so the model's
    `period` argument is resolved but unused: HRM ignores the
    `date_from`/`date_to` this tool still sends and reports whichever period
    `resolve_period()` picks server-side (most recent one payroll has
    actually run in).

    `needs_company` is handled by `query_dataset` before this is ever
    called -- see its own docstring for why. Only `periods_exist` is
    checked here, falling through to the generic "no data" reply the same
    way every other formatter's empty case does.
    """
    if not data.get('periods_exist'):
        return None

    totals = data.get('totals') or {}
    disbursement = data.get('disbursement') or {}
    coverage = data.get('coverage') or {}
    period = data.get('period') or {}
    company = (data.get('company') or {}).get('name', 'this company')

    text = (
        f"Payroll summary for {company}, {period.get('name', 'the current period')} — "
        f"{_taka(totals.get('net'))} net across {totals.get('employees', 0)} employees "
        f"(gross {_taka(totals.get('gross'))}, deductions {_taka(totals.get('deductions'))}); "
        f"{disbursement.get('paid_count', 0)} paid, "
        f"{disbursement.get('unpaid_count', 0)} unpaid; "
        f"{coverage.get('missing', 0)} of {coverage.get('expected', 0)} expected "
        f"employees have no payroll record."
    )
    return text, {
        'company': company, 'period': period, 'totals': totals,
        'disbursement': disbursement, 'coverage': coverage,
    }


def _within(data, range_):
    """``data`` with only the pay periods that fall in ``range_``.

    HRM always sends the trailing twelve (`PayrollPeriodsProvider` has no
    `ai_params`), so "this quarter" is answered by narrowing them here. A
    copy: ``data`` may be a stored evidence row another turn will read.
    Rows without dates cannot be placed and are kept.
    """
    start, end = range_.start.isoformat(), range_.end.isoformat()
    rows = data.get('periods') or []
    kept = [
        row for row in rows
        if not (row.get('start_date') and row.get('end_date'))
        or (row['start_date'] <= end and row['end_date'] >= start)
    ]
    oldest = next((row.get('start_date') for row in rows if row.get('start_date')), None)
    return {
        **data, 'periods': kept, 'asked': range_.label,
        'latest': rows[-1] if rows else None,
        # The range reaches back past what HRM sends.
        'cut_short': bool(kept and oldest and start < oldest),
    }


def _format_payroll_periods(range_, data):
    """A trend, not a snapshot -- the last 12 pay periods, oldest first
    (`PayrollPeriodsProvider` has no `ai_params`, so `group_by`/`compare` do
    not apply, same as `payroll_summary`; `needs_company` is handled by
    `query_dataset` before this is ever called). A `period` the caller named
    narrows the twelve -- see `_within`.
    """
    if not data.get('periods_exist'):
        return None

    periods = data.get('periods') or []
    company = (data.get('company') or {}).get('name', 'this company')
    asked = data.get('asked')
    if not periods:
        latest = data.get('latest')
        if not (asked and latest):
            return None
        return (
            f"No pay period for {company} falls in {asked}. The most recent "
            f"one on record is {latest.get('name')}: "
            f"{_taka(latest.get('net'))} net, {latest.get('employees', 0)} "
            f"employees.",
            {'company': company, 'periods': [], 'latest': latest},
        )

    lines = [
        f"- {row.get('name')}: {_taka(row.get('net'))} net, "
        f"{row.get('employees', 0)} employees, "
        f"{row.get('disbursement_rate') or 0:.0f}% disbursed"
        for row in periods
    ]
    if asked:
        head = (f"Payroll for {company} in {asked} — {len(periods)} pay "
                f"period(s), oldest first:\n")
    else:
        head = (f"Payroll over the last {len(periods)} periods for {company}, "
                f"oldest first:\n")
    text = head + '\n'.join(lines)
    if data.get('cut_short'):
        text += ("\nOnly the last 12 pay periods are kept here; earlier ones "
                 "in that range are not shown.")
    return text, {'company': company, 'periods': periods}


def _format_payroll_deductions(range_, data):
    """A breakdown by deduction family, in the order payroll applies them --
    not sorted by size (`PayrollDeductionsProvider` has no `ai_params`, so
    `period`/`group_by`/`compare` all do not apply, same as `payroll_summary`;
    `needs_company` is handled by `query_dataset` before this is ever
    called). Families and the department breakdown are already capped at
    HRM's own `TOP_N`, so nothing here truncates further.
    """
    if not data.get('periods_exist'):
        return None

    families = data.get('families') or []
    if not families:
        return None

    period = data.get('period') or {}
    company = (data.get('company') or {}).get('name', 'this company')
    lines = [f"- {row.get('label')}: {_taka(row.get('total'))}" for row in families]
    text = (
        f"Payroll deductions for {company}, {period.get('name', 'the current period')} "
        f"({_taka(data.get('total_deductions'))} total off "
        f"{_taka(data.get('total_earnings'))} earned), in the order they're "
        f"applied:\n" + '\n'.join(lines)
    )
    return text, {
        'company': company, 'period': period,
        'total_deductions': data.get('total_deductions'),
        'total_earnings': data.get('total_earnings'),
        'families': families,
    }


def _format_payroll_exceptions(range_, data):
    """What is wrong with payroll right now, worst first -- a snapshot, not a
    period range (`PayrollExceptionsProvider` has no `ai_params`, so
    `period`/`group_by`/`compare` all do not apply, same as
    `payroll_summary`; `needs_company` is handled by `query_dataset` before
    this is ever called). Each group's rows are already capped at HRM's own
    `TOP_N`, so this only names the worst row per group, not every one.
    """
    groups = data.get('groups') or []
    if not groups:
        return None

    company = (data.get('company') or {}).get('name', 'this company')
    total = data.get('total', 0)
    lines = []
    for group in groups:
        rows = group.get('rows') or []
        detail = f" -- e.g. {rows[0].get('title')}" if rows else ''
        lines.append(f"- {group.get('label')}: {group.get('count', 0)}{detail}")

    text = (
        f"Payroll exceptions for {company} — {total} issue(s) across "
        f"{len(groups)} categor{'y' if len(groups) == 1 else 'ies'}, worst "
        f"first:\n" + '\n'.join(lines)
    )
    return text, {'company': company, 'total': total, 'groups': groups}


def _format_payroll_forecast(range_, data):
    """An estimate, not a period range (`PayrollForecastProvider` has no
    `ai_params`, so `period`/`group_by`/`compare` all do not apply, same as
    every other payroll snapshot; `needs_company` is handled by
    `query_dataset` before this is ever called). `not_modelled` is stated in
    every reply, not just available on request -- the provider's own
    docstring says an omission that isn't visible reads as completeness,
    and dropping it here would recreate exactly that failure at the last
    step.
    """
    if not data.get('estimate'):
        return None

    base = data.get('base') or {}
    estimate = data.get('estimate') or {}
    recovery = data.get('committed_recovery') or {}
    next_period = data.get('next_period') or {}
    base_period = data.get('base_period') or {}
    company = (data.get('company') or {}).get('name', 'this company')
    not_modelled = data.get('not_modelled') or []

    change_percent = estimate.get('change_percent')
    pct_text = f", {change_percent:.1f}%" if change_percent is not None else ''

    text = (
        f"Payroll forecast for {company}, {next_period.get('name', 'the next period')} "
        f"(based on {base_period.get('name', 'the last settled period')}) — "
        f"estimated {_taka(estimate.get('gross'))} gross "
        f"({_taka(estimate.get('change'))} change{pct_text} from "
        f"{_taka(base.get('gross'))}). Committed loan/advance recovery next "
        f"period: {_taka(recovery.get('total'))} (a deduction from net pay, "
        f"not a change in cost). Not modelled: {'; '.join(not_modelled)}."
    )
    return text, {
        'company': company, 'base_period': base_period, 'next_period': next_period,
        'base': base, 'estimate': estimate, 'committed_recovery': recovery,
        'not_modelled': not_modelled,
    }


def _format_payroll_comparison(range_, data):
    """The current pay period against the previous one payroll actually ran
    in -- always that pairing, never a model-chosen second period
    (`PayrollComparisonProvider` has no `ai_params`, so `period`/`group_by`/
    `compare` all do not apply; `compare` in particular would be redundant
    here since this dataset already *is* a comparison by construction, not
    an optional add-on the way it is for a summary or breakdown. `needs_company`
    is handled by `query_dataset` before this is ever called).
    """
    if not data.get('periods_exist'):
        return None

    baseline = data.get('baseline')
    comparison = data.get('comparison')
    if not baseline or not comparison:
        return None

    movement = data.get('movement') or {}
    reconciliation = data.get('reconciliation') or {}
    company = (data.get('company') or {}).get('name', 'this company')
    net = movement.get('net') or {}
    gross = movement.get('gross') or {}
    employees = movement.get('employees') or {}

    parts_text = '; '.join(
        f"{p.get('label')}: {_taka(p.get('amount'))} ({p.get('count', 0)})"
        for p in reconciliation.get('parts') or []
    )
    residual = reconciliation.get('residual')
    residual_note = (
        f" Residual: {_taka(residual)} (movement not explained by any group)."
        if residual and residual != '0.00' else ''
    )

    text = (
        f"Payroll comparison for {company}: {baseline.get('name')} vs "
        f"{comparison.get('name')} — net pay {_taka(net.get('value'))} vs "
        f"{_taka(net.get('compare_value'))} ({_taka(net.get('change'))} "
        f"change); gross {_taka(gross.get('value'))} vs "
        f"{_taka(gross.get('compare_value'))}; {employees.get('value', 0)} "
        f"employees vs {employees.get('compare_value', 0)}. Movement: "
        f"{parts_text}.{residual_note}"
    )
    return text, {
        'company': company, 'baseline': baseline, 'comparison': comparison,
        'movement': movement, 'reconciliation': reconciliation,
    }


def _format_payroll_disbursement(range_, data):
    """Who has been paid this period, run by run -- a snapshot, not a period
    range (`PayrollDisbursementProvider` has no `ai_params`, so
    `period`/`group_by`/`compare` all do not apply, same as every other
    payroll snapshot; `needs_company` is handled by `query_dataset` before
    this is ever called). Reachable only for a caller holding the
    mark-as-pay grant -- HRM omits the dataset entirely for anyone else, the
    same way `ai_access` omits any dataset the caller's permissions do not
    reach, so this formatter never has to think about who can see it.
    """
    if not data.get('periods_exist'):
        return None

    totals = data.get('totals') or {}
    if not totals:
        return None

    company = (data.get('company') or {}).get('name', 'this company')
    period = data.get('period') or {}
    runs = data.get('runs') or []
    unpaid = data.get('unpaid_people') or {}
    methods = data.get('methods') or []

    rate = totals.get('rate')
    rate_text = f"{rate:.0f}%" if rate is not None else 'not available'

    text = (
        f"Payroll disbursement for {company}, {period.get('name', 'the current period')} "
        f"— {rate_text} disbursed ({totals.get('paid_count', 0)} of "
        f"{totals.get('employees', 0)} employees paid, "
        f"{_taka(totals.get('paid_amount'))} of {_taka(totals.get('net'))}); "
        f"{_taka(totals.get('outstanding'))} outstanding across "
        f"{totals.get('runs_awaiting', 0)} run(s)."
    )

    # HRM does not cap this list -- capped here too, defensively, the same
    # way every other formatter treats a list it did not itself bound.
    awaiting = [row for row in runs if row.get('has_outstanding')]
    if awaiting:
        shown = awaiting[:_AWAITING_LIMIT]
        lines = [
            f"- {row.get('name')}: {row.get('unpaid_count', 0)} unpaid, "
            f"{_taka(row.get('outstanding'))} outstanding"
            for row in shown
        ]
        if len(awaiting) > _AWAITING_LIMIT:
            lines.append(f"- ...and {len(awaiting) - _AWAITING_LIMIT} more run(s).")
        text += "\nRuns with money still to move:\n" + '\n'.join(lines)

    if unpaid.get('count'):
        example = ''
        if unpaid.get('rows'):
            top = unpaid['rows'][0]
            example = f" -- e.g. {top.get('name')} ({_taka(top.get('amount'))})"
        text += (
            f"\n{unpaid['count']} unpaid record(s) totalling "
            f"{_taka(unpaid.get('total'))}{example}."
        )

    if methods:
        method_text = '; '.join(
            f"{m.get('label')}: {m.get('count', 0)} ({_taka(m.get('amount'))})"
            for m in methods
        )
        text += f"\nPaid via: {method_text}."

    return text, {
        'company': company, 'period': period, 'totals': totals,
        'runs': runs, 'unpaid_people': unpaid, 'methods': methods,
    }


_FORMATTERS = {
    'my_attendance': _format_my_attendance,
    'my_payslips': _format_my_payslips,
    'my_pay_forecast': _format_my_pay_forecast,
    'attendance_summary': _format_summary,
    'attendance_series': _format_series,
    'attendance_breakdown': _format_breakdown,
    'workforce_summary': _format_workforce_summary,
    'workforce_breakdown': _format_workforce_breakdown,
    'headcount_series': _format_headcount_series,
    'leave_summary': _format_leave_summary,
    'payroll_summary': _format_payroll_summary,
    'payroll_periods': _format_payroll_periods,
    'payroll_deductions': _format_payroll_deductions,
    'payroll_exceptions': _format_payroll_exceptions,
    'payroll_forecast': _format_payroll_forecast,
    'payroll_comparison': _format_payroll_comparison,
    'payroll_disbursement': _format_payroll_disbursement,
}


def _rounded_rate(value):
    """A rate to one decimal place, matching HRM's own ``rate_display`` --
    found live: without this, a delta prints HRM's full float precision
    ("28.153 percentage points") instead of the one decimal every rate is
    otherwise shown at."""
    return None if value is None else round(value, 1)


def _format_summary_compare(range_, current, previous):
    now = current.get('totals') or {}
    then = previous.get('totals') or {}
    if not now or not then:
        return None

    rate_delta = compute.delta(_rounded_rate(now.get('rate')), _rounded_rate(then.get('rate')))
    delta_phrase = rate_delta.phrase('points') if rate_delta else 'no prior figure'

    text = (
        f"Attendance summary for {range_.label} vs {range_.compare_label} — "
        f"{now.get('rate_display') or 'rate not available'} vs "
        f"{then.get('rate_display') or 'rate not available'} ({delta_phrase}); "
        f"{now.get('present', 0)} present-days vs {then.get('present', 0)}, "
        f"{now.get('absent', 0)} absent-days vs {then.get('absent', 0)}."
    )
    return text, {
        'period': range_.label, 'compare_period': range_.compare_label,
        'totals': now, 'compare_totals': then,
    }


def _format_breakdown_compare(range_, current, previous):
    now_rows = current.get('rows') or []
    then_by_key = {row.get('key'): row for row in (previous.get('rows') or [])}
    if not now_rows:
        return None

    by = current.get('by', 'group')
    ranked = compute.rank_declines([
        (row.get('key'), _rounded_rate(row.get('rate')),
         _rounded_rate((then_by_key.get(row.get('key')) or {}).get('rate')))
        for row in now_rows
    ])
    now_by_key = {row.get('key'): row for row in now_rows}

    lines = []
    for key, rate_delta in ranked:
        row = now_by_key[key]
        phrase = rate_delta.phrase('points') if rate_delta else 'no prior figure'
        lines.append(f"- {key}: {row.get('rate_display') or 'no rate'} ({phrase})")

    text = (
        f"Attendance by {by} for {range_.label} vs {range_.compare_label}, "
        f"worst decline first:\n" + '\n'.join(lines)
    )
    return text, {'by': by, 'rows': now_rows, 'compare_rows': previous.get('rows') or []}


def _format_workforce_summary_compare(range_, current, previous):
    now_h = current.get('headcount') or {}
    now_m = current.get('movement') or {}
    then_h = previous.get('headcount') or {}
    then_m = previous.get('movement') or {}
    if not now_h or not then_h:
        return None

    employed_delta = compute.delta(now_h.get('employed'), then_h.get('employed'))
    phrase = employed_delta.phrase('people') if employed_delta else 'no prior figure'

    text = (
        f"Workforce for {range_.label} vs {range_.compare_label} — "
        f"{now_h.get('employed', 0)} employed vs {then_h.get('employed', 0)} "
        f"({phrase}); {now_m.get('joiners', 0)} joiners vs "
        f"{then_m.get('joiners', 0)}, {now_m.get('leavers', 0)} leavers vs "
        f"{then_m.get('leavers', 0)}."
    )
    return text, {
        'period': range_.label, 'compare_period': range_.compare_label,
        'headcount': now_h, 'compare_headcount': then_h,
        'movement': now_m, 'compare_movement': then_m,
    }


def _format_workforce_breakdown_compare(range_, current, previous):
    now_rows = current.get('rows') or []
    then_by_key = {row.get('key'): row for row in (previous.get('rows') or [])}
    if not now_rows:
        return None

    by = current.get('by', 'group')
    ranked = compute.rank_declines([
        (row.get('key'), row.get('value'),
         (then_by_key.get(row.get('key')) or {}).get('value'))
        for row in now_rows
    ])
    now_by_key = {row.get('key'): row for row in now_rows}

    lines = []
    for key, value_delta in ranked:
        row = now_by_key[key]
        phrase = value_delta.phrase('people') if value_delta else 'no prior figure'
        lines.append(f"- {key}: {row.get('value', 0)} ({phrase})")

    text = (
        f"Headcount by {by} for {range_.label} vs {range_.compare_label}, "
        f"biggest decline first:\n" + '\n'.join(lines)
    )
    return text, {'by': by, 'rows': now_rows, 'compare_rows': previous.get('rows') or []}


_COMPARE_FORMATTERS = {
    'attendance_summary': _format_summary_compare,
    'attendance_breakdown': _format_breakdown_compare,
    'workforce_summary': _format_workforce_summary_compare,
    'workforce_breakdown': _format_workforce_breakdown_compare,
}

#: Datasets ``compare`` may be used with -- exactly the datasets with a
#: compare formatter. Neither ``*_series`` dataset is here -- see the module
#: docstring for why a trend has no single-line delta to report.
_COMPARABLE = frozenset(_COMPARE_FORMATTERS)


def _for_company(context, company_id):
    """The same context, asking about ``company_id``."""
    import dataclasses

    if dataclasses.is_dataclass(context):
        return dataclasses.replace(context, company_reference_id=company_id)
    return context


def _scope_for(context):
    """The identity `evidence.reuse.find` matches on, alongside provider and
    period. A dict, not a string, because reuse compares it by equality --
    and sorted, so the same set of locations in a different order (which
    `ScopeFilter` gives no guarantee against) still compares equal."""
    return {
        'company_reference_id': context.company_reference_id,
        'location_ids': sorted(str(i) for i in (context.location_ids or ())),
    }


def _reuse_provider(hrm_key, group_by):
    """`group_by` changes what the provider actually returns -- a breakdown
    by department and one by location are different questions against the
    same dataset key -- so a row fetched for one must never answer the
    other. Folded into the provider identity here rather than into `scope`,
    since it is a property of the *request*, not of who is asking."""
    return f'{hrm_key}#{group_by}' if group_by else hrm_key


def _evidence_from_envelope(hrm_key, group_by, context, params, period_start,
                             period_end, payload):
    """One :class:`EvidenceRecord` from one real `ai_access` response.

    Only called on an actual fetch (never on a reuse hit -- there is nothing
    new to record then). `computed_at`/`ttl_seconds` come from the envelope
    HRM's own `AnalyticsProvider._envelope` builds, copied rather than
    re-derived: this row's freshness must reflect what HRM said about the
    data it returned, not this tool's guess.
    """
    meta = (payload or {}).get('meta') or {}
    return EvidenceRecord(
        provider=_reuse_provider(hrm_key, group_by), service='hrm',
        tool_name='query_dataset', params=dict(params),
        scope=_scope_for(context), period_start=period_start, period_end=period_end,
        computed_at=parse_datetime((payload or {}).get('computed_at') or ''),
        ttl_seconds=meta.get('ttl_seconds'),
        values=(payload or {}).get('data') or {},
        coverage=((payload or {}).get('data') or {}).get('coverage'),
    )


def _fetch(hrm_key, group_by, context, params, period_start, period_end,
           evidence_records):
    """One period's worth of data: a fresh :class:`EvidenceRecord` reused
    lookup's stored payload, or a real HRM call -- reuse is checked first, so
    a period this same conversation already asked about within the
    provider's own ttl is never asked for twice.

    Appends to ``evidence_records`` only on a real fetch; a reuse hit adds
    nothing, since the row it is reading already exists and re-persisting it
    would just duplicate it under a new id.

    The reuse lookup is wrapped in its own ``try`` -- it is an optimisation,
    never a correctness requirement, and a failure in it (a bad
    ``conversation_id``, a database this call happens not to have) must fall
    through to a real fetch exactly as if nothing had been cached, not
    surface as "this could not be looked up" the way an actual HRM failure
    does below.
    """
    scope = _scope_for(context)
    reused = None
    try:
        reused = reuse.find(
            context.conversation_id, _reuse_provider(hrm_key, group_by), scope,
            period_start, period_end,
        )
    except Exception:
        logger.warning(
            "evidence.reuse.find failed for %s; fetching fresh", hrm_key,
            exc_info=True,
        )
    if reused is not None:
        return reused.values

    payload = get('/api/ai-access/query/', context, params)
    evidence_records.append(_evidence_from_envelope(
        hrm_key, group_by, context, params, period_start, period_end, payload,
    ))
    return (payload or {}).get('data') or {}


def query_dataset(arguments, context):
    name = arguments.get('dataset')
    hrm_key = _DATASETS.get(name)
    if not hrm_key:
        known = ', '.join(_DATASETS) or 'none'
        return invalid(
            f"{name!r} is not a dataset this can query. Datasets available: "
            f"{known}."
        )

    kind = arguments.get('period') or 'this_month'
    if kind not in periods.KINDS:
        return invalid(
            f"{kind!r} is not a period this understands. Use one of: "
            f"{', '.join(sorted(periods.KINDS))}."
        )

    compare = arguments.get('compare')
    if compare and compare not in periods.COMPARISONS:
        return invalid(
            f"{compare!r} is not a comparison this understands. Use one of: "
            f"{', '.join(sorted(periods.COMPARISONS))}."
        )
    if compare and name not in _COMPARABLE:
        return invalid(
            f"'compare' is not supported for {name!r}. Use it with "
            f"{' or '.join(sorted(_COMPARABLE))}."
        )

    range_ = periods.resolve(kind, date.today(), compare_to=compare or None)

    params = {
        'dataset': hrm_key,
        'date_from': range_.start.isoformat(),
        'date_to': range_.end.isoformat(),
    }

    # Their own company unless they named another -- see `_company`.
    company, problem = _company.choose(context, arguments.get('company'))
    if problem is not None:
        return problem
    if company.id is not None:
        params['company'] = company.id
        # The reuse lookup matches on scope: an answer about one company must
        # never be served for a question about another.
        context = _for_company(context, company.id)

    group_by = arguments.get('group_by')
    if group_by:
        choices = _GROUP_BY_CHOICES.get(name)
        if choices is None:
            return invalid(
                f"'group_by' does not apply to {name!r}. Use it with "
                f"{' or '.join(sorted(_GROUP_BY_CHOICES))}."
            )
        if group_by not in choices:
            return invalid(
                f"{group_by!r} is not a valid group_by for {name!r}. Use "
                f"one of: {', '.join(choices)}."
            )
        params['by'] = group_by

    evidence_records = []
    try:
        data = _fetch(
            hrm_key, group_by, context, params, range_.start, range_.end,
            evidence_records,
        )
        compare_data = None
        if compare:
            compare_params = {**params,
                               'date_from': range_.compare_start.isoformat(),
                               'date_to': range_.compare_end.isoformat()}
            compare_data = _fetch(
                hrm_key, group_by, context, compare_params,
                range_.compare_start, range_.compare_end, evidence_records,
            )
    except Exception:
        logger.warning("query_dataset(%s) failed", name)
        return unavailable(
            "HRM could not be reached for this, so it could not be looked up."
        )

    evidence = tuple(evidence_records)

    # `payroll_summary` is the one dataset so far where HRM itself, not
    # emptiness, is the reason nothing can be totalled: a caller in scope of
    # more than one company gets `needs_company` instead of a cross-company
    # total (`PayrollProvider.resolve_company`, HRM repo). Handled here,
    # before the per-dataset formatter, rather than inventing a company
    # selection mechanism nobody asked for -- see progress.md's payroll note.
    if data.get('needs_company'):
        return empty(
            f"Payroll needs one company chosen first -- you have "
            f"{data.get('company_count', 'more than one')} companies in scope, "
            f"and their pay periods don't share one total. Pick a company on "
            f"the payroll dashboard tab and ask again.",
            evidence=evidence,
        )

    # The one payroll dataset a named period means something for: it narrows
    # the trailing twelve. Left out, all twelve are the answer.
    if name == 'payroll_periods' and arguments.get('period'):
        data = _within(data, range_)

    if compare:
        formatted = _COMPARE_FORMATTERS[name](range_, data, compare_data or {})
    else:
        formatted = _FORMATTERS[name](range_, data)

    if formatted is None and name == 'my_payslips':
        # Not tied to a period, so "none for October" would be the wrong thing
        # to say: there is simply none.
        return empty("No payslip is on file for you yet.", evidence=evidence)
    if formatted is None:
        return empty(f"No {name.replace('_', ' ')} data for {range_.label}.", evidence=evidence)

    text, result_data = formatted
    return ok(text, data=result_data, evidence=evidence, note=company.note)


register_tool(ToolSpec(
    name='query_dataset',
    description=(
        "Look up a period analytics dataset about attendance, workforce or "
        "payroll. my_attendance: the CALLER'S OWN attendance for a period -- "
        "rate, present/absent/late/on-leave days ('my attendance', 'how is "
        "my attendance', 'was I present', 'how many days have I been late', "
        "'my attendance rate'). my_payslips: the CALLER'S OWN most recent "
        "payslip -- net pay and whether it was paid or only calculated "
        "('my payslip', 'what is my payslip', 'my pay slip', 'my last "
        "payslip', 'my net pay'). Only the most recent one -- a specific "
        "past period is not supported yet, say so rather than guessing. "
        "my_pay_forecast: the CALLER'S OWN estimated pay for the pay period "
        "covering today, from attendance and salary structure, always "
        "stating what it excludes (tax, statutory deductions, allowances, "
        "bonuses) ('my pay forecast', 'what will I be paid', 'what is my "
        "expected pay', 'how much will I get paid this month'). Neither "
        "takes a chosen period -- 'period'/'group_by'/'compare' do not apply "
        "to either, the same as every payroll snapshot below. Use this, "
        "never attendance_summary, whenever "
        "the question is about the person asking. attendance_summary: "
        "overall rate and coverage for the population the caller can see -- "
        "NOT the caller's own attendance, use my_attendance for that "
        "('attendance rate this month', 'how is attendance company-wide'). "
        "attendance_series: attendance trend over time. "
        "attendance_breakdown (group_by department/location): attendance "
        "ranked by group ('worst department for attendance'). "
        "workforce_summary: headcount and joiners/leavers ('how many people "
        "joined this month'). workforce_breakdown (group_by department, "
        "location, designation, status, gender, age_band, tenure_band): "
        "headcount ranked by group. headcount_series: headcount trend. "
        "leave_summary: today's leave picture -- on leave, pending requests, "
        "unexplained absences ('leave summary'). payroll_summary: one pay "
        "period's cost and disbursement -- what it cost, how many are paid, "
        "how many are missing a record ('payroll summary', 'how much did "
        "payroll cost'). payroll_periods: payroll cost and disbursement over "
        "the last 12 pay periods, one line per period, not a single total "
        "('payroll trend', 'payroll over the last few months'). Leave "
        "'period' out for all twelve; pass it ONLY when the user named a "
        "span ('payroll this quarter' -> this_quarter, 'payroll this year' "
        "-> this_year) to get just the pay periods inside it. "
        "payroll_deductions: what came off pay this period, family by "
        "family, in the order payroll applies them, not sorted by size "
        "('payroll deductions', 'what came off pay', 'deduction breakdown'). "
        "payroll_exceptions: what is wrong with payroll right now, worst "
        "first -- failed ERP postings, stalled runs, overdue payments, "
        "zero-take-home records, missing records ('payroll exceptions', "
        "'payroll issues', 'what needs attention in payroll'). "
        "payroll_forecast: an estimate of the next pay period's cost from "
        "the last settled period plus joiners/leavers/increments, always "
        "with what it does not model stated alongside it ('payroll "
        "forecast', 'next payroll cost', 'what will payroll cost next "
        "period'). "
        "payroll_comparison: this pay period against the previous one "
        "payroll ran, decomposed into who joined, who left and whose pay "
        "changed ('payroll comparison', 'why did payroll change', 'compare "
        "this month's payroll to last month'). "
        "payroll_disbursement: who has been paid this period, run by run, "
        "and who is still owed -- only visible to a caller who can mark "
        "payroll as paid ('payroll disbursement', 'who has been paid', "
        "'unpaid salaries', 'outstanding payroll'). "
        "leave_summary, payroll_summary, payroll_deductions, "
        "payroll_exceptions, payroll_forecast, payroll_comparison and "
        "payroll_disbursement are snapshots and payroll_periods is a fixed "
        "trailing trend: period/group_by/compare do not apply to any of "
        "the eight (except 'period' on payroll_periods, as above) -- "
        "payroll_comparison already IS a fixed comparison by "
        "construction, so its own 'compare' has no separate argument -- "
        "and all seven payroll datasets ask the caller to pick a company "
        "first if they hold more than one. compare='previous_period' "
        "or 'same_period_last_year' works on any summary or breakdown for a "
        "change over time -- not on either series dataset, leave_summary, "
        "payroll_summary, payroll_periods, payroll_deductions, "
        "payroll_exceptions, payroll_forecast, payroll_comparison or "
        "payroll_disbursement. Not for a single day's "
        "attendance headcount (attendance_today), not for who is on leave on "
        "a given day (who_is_on_leave), not for anyone else's own record "
        "(my_attendance, my_payslips and my_pay_forecast are the caller's "
        "own, and only the caller's own)."
    ),
    summary='Look up attendance, workforce or payroll figures for a period',
    parameters={
        'type': 'object',
        'properties': {
            'dataset': {
                'type': 'string',
                'enum': list(_DATASETS.keys()),
                'description': 'Which dataset to look up.',
            },
            'period': {
                'type': 'string',
                'enum': sorted(periods.KINDS),
                'description': (
                    'A named period, e.g. this_month, last_quarter. '
                    'Defaults to this_month.'
                ),
            },
            'company': _company.COMPANY_ARGUMENT,
            'group_by': {
                'type': 'string',
                'enum': sorted({choice for choices in _GROUP_BY_CHOICES.values()
                                 for choice in choices}),
                'description': (
                    "Only for the two *_breakdown datasets -- see the tool "
                    "description for which choices apply to which. Ignored "
                    "otherwise."
                ),
            },
            'compare': {
                'type': 'string',
                'enum': sorted(periods.COMPARISONS),
                'description': (
                    "Compare against another period: 'previous_period' or "
                    "'same_period_last_year'. Only for the two summary and "
                    "two breakdown datasets, not either series dataset."
                ),
            },
        },
        'required': ['dataset'],
    },
    handler=query_dataset,
    requires=(('hr-dashboard', 'view'),),
    scope=Scope.COMPANY,
    # No bare 'department', 'worst', 'status', 'location' or similar --
    # every one of those is an ordinary word that shows up in messages with
    # nothing to do with attendance or workforce ('a meeting with HR
    # department'), and this router scores single words on their own, not
    # just inside the phrases below. Every grouped-by-dimension use case is
    # carried through multi-word phrases instead, which score higher and
    # only match together. See the trigger-word regression this task already
    # caused once, noted in progress.md.
    triggers=('rate', 'trend', 'coverage', 'attendance rate', 'this month',
              'this quarter', 'last month', 'last quarter', 'breakdown',
              'headcount', 'joiners', 'leavers', 'workforce'),
    phrases=('my attendance', 'how is my attendance', "how's my attendance",
              'my attendance rate', 'was i present', 'have i been late',
              'my present days', 'my absent days', 'am i on leave',
              'my payslip', "what's my payslip", 'my pay slip',
              'my last payslip', 'my most recent payslip', 'my net pay',
              'download my payslip', 'my salary slip', 'my pay forecast',
              'what will i be paid', 'what will my pay be',
              'my expected pay', 'how much will i be paid',
              'how much will i get paid', 'my projected pay',
              'attendance rate', 'how is attendance', "how's attendance",
              'attendance by department', 'attendance by location',
              'worst department', 'worst location', 'compare attendance',
              'attendance compared', 'attendance vs last',
              'headcount by department', 'headcount by location',
              'headcount by designation', 'headcount by status',
              'headcount by gender', 'how many employees',
              'how many people joined', 'how many people left',
              'workforce by department', 'leave summary', 'leave overview',
              'leave situation', 'pending leave requests',
              'how many pending leave', 'how many people on leave',
              'how many are on leave', 'payroll summary',
              'payroll cost', 'how much did payroll cost',
              'pay period summary', 'payroll overview',
              'payroll trend', 'payroll over time', 'payroll history',
              'last few pay periods', 'previous pay periods',
              'payroll deductions', 'deduction breakdown',
              'what came off pay', 'what got deducted',
              'payroll exceptions', 'payroll issues',
              'what needs attention in payroll', 'payroll problems',
              'payroll forecast', 'next payroll cost',
              'what will payroll cost next period', 'projected payroll',
              'payroll comparison', 'why did payroll change',
              'compare payroll to last month', 'payroll vs last month',
              'payroll disbursement', 'who has been paid',
              'unpaid salaries', 'outstanding payroll'),
))
