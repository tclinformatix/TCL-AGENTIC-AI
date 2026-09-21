"""The abilities themselves.

Read-only, for now, and that is a deliberate stopping point rather than an
unfinished one: the write path exists and is enforced end to end
(``mutating=True`` in a spec, the tier ceiling in :mod:`agent.budget`, the
refusal in :mod:`agent.tools.executor`), but no tool declares it yet. When one
does, nothing above it has to change.

Each handler does the same four things, and the third is the one that matters
most on a small model:

1. Call HRM or ERP **with the caller's token**, so the far side applies that
   person's permissions to the same request it would have applied had they
   clicked the button.
2. Interpret the response into one :class:`~agent.tools.results.ToolResult`,
   keeping "nothing found" and "could not look" apart.
3. **Format and summarise in Python.** The model receives a short, already
   totalled, already sorted piece of text -- not a JSON payload. This is worth
   being explicit about, because handing the raw body to the model is the
   obvious thing to do and it is wrong twice over: a nested JSON body is
   hundreds of tokens of braces and keys that a 3B model spends its attention
   parsing instead of answering, and a model asked to add up a column will
   sometimes get it wrong. Python does not get it wrong, and it costs nothing.
   What reaches the model is a finding it can put into a sentence.
4. Say what the answer covers, when it covers less than the question implied.

The permission pairs in ``requires`` are HRM's own, copied from the
``@require_permission`` decorators that guard the endpoints being called --
``employee-leave:view`` for leave self-service, ``leave-approval:view`` for the
approvals queue, ``record-attendance:view`` for attendance. They are not
approximations: if they drift from HRM's decorators, this service starts
offering tools that the far side then refuses, and the user gets a confusing
"I can do this" followed by "it did not work".
"""
import logging
from datetime import date

from service_gateway.hrm import hrm

from .registry import Scope, ToolSpec, register_tool
from .results import empty, ok, unavailable

logger = logging.getLogger('nexora_ai.agent')

#: Someone is waiting on a cursor. One attempt, a tight ceiling: a tool that
#: takes twenty seconds to fail has already ruined the reply it was meant to
#: improve, and the gateway's default of two retries would treble that.
TIMEOUT = 12
RETRIES = 0


def _get(path, context, params=None):
    """A GET to HRM as the caller. Raises for the executor to interpret."""
    return hrm.get(
        path,
        params=params or {},
        user_token=context.user_token,
        timeout=TIMEOUT,
        retries=RETRIES,
    )


def _rows(payload, *keys):
    """The list inside an HRM response, whichever key it used.

    HRM's endpoints return sometimes a bare list, sometimes ``{'data': [...]}``,
    sometimes ``{'results': [...]}``. Guessing wrong yields an empty list,
    which this service would then report as "you have no leave" -- a confident,
    specific, wrong answer. So the keys are tried explicitly and an unreadable
    shape is a failure, not an emptiness.
    """
    if isinstance(payload, list):
        return payload
    if not isinstance(payload, dict):
        return None
    for key in keys + ('data', 'results', 'balances', 'requests'):
        value = payload.get(key)
        if isinstance(value, list):
            return value
    return None


def _number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _clean(value, fallback='—'):
    text = str(value).strip() if value is not None else ''
    return text or fallback


def _name(row, *keys, fallback='—'):
    """A display name out of whichever key HRM used, flat or nested.

    HRM serialises a related object sometimes as ``leave_type_name``, sometimes
    as ``leave_type`` (a string), sometimes as ``leave_type`` (an object with
    ``name``). All three appear across the endpoints these tools call. Trying
    them in order here keeps that mess out of every handler, and out of a
    conditional expression whose precedence nobody can read at a glance.
    """
    for key in keys:
        value = row.get(key)
        if isinstance(value, dict):
            value = value.get('name') or value.get('title')
        if value:
            return _clean(value, fallback)
    return fallback


def _this_year():
    return date.today().year


# ---------------------------------------------------------------------------
# Leave -- self-service
# ---------------------------------------------------------------------------

YEAR_PARAM = {
    'type': 'integer',
    'description': 'Calendar year, e.g. 2026. Defaults to the current year.',
}


def leave_balance(arguments, context):
    """How much leave the caller has left, by type."""
    year = arguments.get('year') or _this_year()
    payload = _get('/api/service_leave_management/employee/my-balance/',
                   context, {'year': year})

    rows = _rows(payload, 'balances')
    if rows is None:
        return unavailable(
            f"HRM returned a leave balance response this assistant could not read. "
            f"Tell the user the balance could not be retrieved."
        )
    if not rows:
        return empty(
            f"The user has no leave balance records for {year}. This usually means "
            f"no balance has been opened for them yet, not that they have zero days."
        )

    lines, total_left = [], 0.0
    for row in rows:
        name = _name(row, 'leave_type_name', 'leave_type', fallback='Leave')
        entitled = _number(row.get('total_days') or row.get('entitled_days')
                           or row.get('allocated_days'))
        used = _number(row.get('used_days') or row.get('taken_days'))
        remaining = _number(row.get('remaining_days') or row.get('available_days')
                            or row.get('balance'))

        if remaining is None and entitled is not None and used is not None:
            # Computed here rather than left to the model. A model asked to
            # subtract two numbers will usually be right, and "usually" is not
            # a property anyone wants in a leave balance.
            remaining = entitled - used

        if remaining is not None:
            total_left += remaining

        parts = [name + ':']
        if remaining is not None:
            parts.append(f'{remaining:g} left')
        if entitled is not None:
            parts.append(f'of {entitled:g}')
        if used is not None:
            parts.append(f'({used:g} used)')
        lines.append(' '.join(parts))

    summary = (f'Leave balance for {year} — {total_left:g} days remaining in total:\n'
               + '\n'.join(f'- {line}' for line in lines))
    return ok(summary, data=rows)


def my_leave_requests(arguments, context):
    """The caller's own leave requests."""
    year = arguments.get('year') or _this_year()
    params = {'year': year}
    if arguments.get('status'):
        params['status'] = arguments['status']

    payload = _get('/api/service_leave_management/employee/my-requests/',
                   context, params)

    rows = _rows(payload, 'requests')
    if rows is None:
        return unavailable(
            "HRM returned a leave request list this assistant could not read. "
            "Tell the user their requests could not be retrieved."
        )

    wanted = f" with status {params['status']}" if 'status' in params else ''
    if not rows:
        return empty(f'The user has no leave requests in {year}{wanted}.')

    # Counted here, so the assistant can open with the number without the model
    # having to tally a list it may have read only partly.
    by_status = {}
    for row in rows:
        key = _clean(row.get('status'), 'unknown').lower()
        by_status[key] = by_status.get(key, 0) + 1
    tally = ', '.join(f'{count} {name}' for name, count in sorted(by_status.items()))

    lines = []
    for row in rows[:15]:
        lines.append(
            f"- {_name(row, 'leave_type_name', 'leave_type', fallback='Leave')}, "
            f"{_clean(row.get('leave_start_date'))} to {_clean(row.get('leave_end_date'))}, "
            f"{_clean(row.get('total_days') or row.get('number_of_days'))} day(s), "
            f"{_clean(row.get('status'))}"
        )
    more = f'\n(and {len(rows) - 15} more)' if len(rows) > 15 else ''

    return ok(
        f'{len(rows)} leave request(s) in {year}{wanted} — {tally}:\n'
        + '\n'.join(lines) + more,
        data=rows,
    )


def leave_types(arguments, context):
    """Which kinds of leave the caller may take."""
    payload = _get('/api/service_leave_management/employee/available-types/', context)

    rows = _rows(payload, 'leave_types', 'types')
    if rows is None:
        return unavailable(
            "HRM returned a leave type list this assistant could not read."
        )
    if not rows:
        return empty(
            "No leave types are configured for the user's company. They should "
            "ask their HR administrator."
        )

    lines = []
    for row in rows:
        if isinstance(row, str):
            lines.append(f'- {row}')
            continue
        name = _name(row, 'name', 'leave_type_name', fallback='Leave')
        days = row.get('total_days') or row.get('max_days') or row.get('days_allowed')
        lines.append(f'- {name}' + (f' ({_clean(days)} days per year)' if days else ''))

    return ok('Leave types available to the user:\n' + '\n'.join(lines), data=rows)


# ---------------------------------------------------------------------------
# Leave -- approvals. A manager's queue, not the caller's own record.
# ---------------------------------------------------------------------------

def pending_leave_approvals(arguments, context):
    """Leave requests waiting on the caller to approve."""
    payload = _get('/api/service_leave_management/approvals/pending-approvals/', context)

    rows = _rows(payload, 'approvals', 'pending')
    if rows is None:
        return unavailable(
            "HRM returned an approvals list this assistant could not read."
        )
    if not rows:
        return empty('Nothing is waiting for the user to approve.')

    lines = []
    for row in rows[:15]:
        lines.append(
            f"- {_name(row, 'employee_name', 'employee_full_name', 'employee', fallback='An employee')}: "
            f"{_name(row, 'leave_type_name', 'leave_type', fallback='leave')}, "
            f"{_clean(row.get('leave_start_date'))} to {_clean(row.get('leave_end_date'))}, "
            f"{_clean(row.get('total_days') or row.get('number_of_days'))} day(s)"
        )
    more = f'\n(and {len(rows) - 15} more)' if len(rows) > 15 else ''

    return ok(
        f'{len(rows)} leave request(s) waiting for the user to approve:\n'
        + '\n'.join(lines) + more,
        data=rows,
    )


# ---------------------------------------------------------------------------
# Attendance -- other people, at sites. The location-scoped case.
# ---------------------------------------------------------------------------

def attendance_today(arguments, context):
    """Attendance for one day at the locations the caller may see.

    The location filter comes from ``context.location_ids``, which the executor
    populated from the access snapshot. It is never taken from ``arguments``:
    HRM's analytics endpoint returns the whole company when no ``location_id``
    is passed, so a model-chosen location would be a way to read every site.

    One call per location rather than one unscoped call, and the totals are
    added up here. That is more HTTP than an unfiltered call and it is the only
    version that is correct.
    """
    company_id = getattr(context, 'company_reference_id', None)
    if not company_id:
        return unavailable(
            "The user's company could not be determined, so attendance cannot "
            "be looked up."
        )

    day = arguments.get('date') or date.today().isoformat()
    location_ids = list(context.location_ids or [])
    if not location_ids:
        return empty("The user's account is not assigned to any location.")

    access = context.access
    totals = {'present': 0, 'absent': 0, 'late': 0, 'on_leave': 0, 'expected': 0}
    per_location, failures = [], []

    for location_id in location_ids:
        try:
            payload = _get(
                '/api/service_attendance/attendance-records/analytics/',
                context,
                {'company_id': company_id, 'location_id': location_id,
                 'date': day, 'trend_days': 1},
            )
        except Exception:
            # One site failing must not be reported as that site having nobody
            # present. Named in the result instead, so the assistant can say
            # the figures are incomplete.
            logger.warning("Attendance lookup failed for location %s", location_id)
            failures.append(access.location_name(location_id))
            continue

        headcount = (payload or {}).get('headcount') or {}
        present = int(headcount.get('present') or 0)
        absent = int(headcount.get('absent') or 0)
        late = int(headcount.get('late') or 0)
        on_leave = int(headcount.get('on_leave') or headcount.get('leave') or 0)
        expected = int(headcount.get('total') or headcount.get('expected')
                       or present + absent + on_leave)

        totals['present'] += present
        totals['absent'] += absent
        totals['late'] += late
        totals['on_leave'] += on_leave
        totals['expected'] += expected

        per_location.append(
            f'- {access.location_name(location_id)}: {present} present, '
            f'{absent} absent, {late} late, {on_leave} on leave'
        )

    if not per_location:
        return unavailable(
            'Attendance could not be read for any of the user\'s locations. '
            'Tell them the attendance system is not responding.'
        )

    # The rate is computed here, not by the model, and it is omitted rather
    # than shown as 0% when nobody was expected -- a site with nobody scheduled
    # has no attendance rate, and "0%" reads as a total no-show.
    rate = (f"{totals['present'] / totals['expected'] * 100:.0f}% present"
            if totals['expected'] else 'attendance rate not available')

    note = ''
    if failures:
        note = ('\nIncomplete: no data for ' + ', '.join(failures)
                + '. Say so when reporting these figures.')

    return ok(
        f"Attendance on {day} — {totals['present']} present of "
        f"{totals['expected']} expected ({rate}), {totals['absent']} absent, "
        f"{totals['late']} late, {totals['on_leave']} on leave.\n"
        + '\n'.join(per_location) + note,
        data={'date': day, 'totals': totals},
    )


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

register_tool(ToolSpec(
    name='leave_balance',
    description=(
        "Get how many days of each kind of leave the user has left. Use this "
        "whenever they ask about their leave balance, how many days they have "
        "left, or whether they have enough leave for something."
    ),
    summary='Show your leave balance by type',
    parameters={
        'type': 'object',
        'properties': {'year': YEAR_PARAM},
        'required': [],
    },
    handler=leave_balance,
    requires=(('employee-leave', 'view'),),
    scope=Scope.SELF,
    triggers=('leave', 'balance', 'days', 'remaining', 'entitlement', 'holiday',
              'vacation', 'annual', 'sick', 'casual', 'left'),
))

register_tool(ToolSpec(
    name='my_leave_requests',
    description=(
        "List the user's own leave requests and their approval status. Use this "
        "when they ask what leave they have applied for, whether a request was "
        "approved, or about their leave history."
    ),
    summary='List your leave requests and their status',
    parameters={
        'type': 'object',
        'properties': {
            'year': YEAR_PARAM,
            'status': {
                'type': 'string',
                'enum': ['pending', 'approved', 'rejected', 'cancelled'],
                'description': 'Only requests with this status.',
            },
        },
        'required': [],
    },
    handler=my_leave_requests,
    requires=(('employee-leave', 'view'),),
    scope=Scope.SELF,
    triggers=('leave', 'request', 'requests', 'applied', 'application',
              'approved', 'rejected', 'pending', 'status', 'history'),
))

register_tool(ToolSpec(
    name='leave_types',
    description=(
        "List the kinds of leave the user is allowed to take and how many days "
        "of each their company allows per year. Use this when they ask what "
        "leave they can take or what a leave type is."
    ),
    summary='List the leave types you can take',
    parameters={'type': 'object', 'properties': {}, 'required': []},
    handler=leave_types,
    requires=(('employee-leave', 'view'),),
    scope=Scope.REFERENCE,
    triggers=('leave', 'types', 'type', 'kinds', 'policy', 'entitled',
              'eligible', 'allowed'),
))

register_tool(ToolSpec(
    name='pending_leave_approvals',
    description=(
        "List leave requests that are waiting for the user to approve or reject. "
        "Use this when they ask what is waiting for them, what needs approving, "
        "or about their approval queue. This does NOT approve anything."
    ),
    summary='List leave requests waiting for your approval',
    parameters={'type': 'object', 'properties': {}, 'required': []},
    handler=pending_leave_approvals,
    requires=(('leave-approval', 'view'),),
    scope=Scope.SELF,
    triggers=('approve', 'approval', 'approvals', 'pending', 'waiting',
              'queue', 'sign', 'authorise', 'authorize', 'team'),
    denied_hint=(
        'You are not set up as a leave approver, so there is no approval queue '
        'for you. If that is wrong, your Nexora administrator can grant you '
        'leave-approval:view.'
    ),
))

register_tool(ToolSpec(
    name='attendance_today',
    description=(
        "Get attendance figures — present, absent, late, on leave — for a single "
        "day, for the locations the user is allowed to see. Use this when they "
        "ask who is in, how many people are absent, or about attendance on a "
        "date. Do not use it for the user's own attendance."
    ),
    summary='Show attendance for a day at your locations',
    parameters={
        'type': 'object',
        'properties': {
            'date': {
                'type': 'string',
                'description': 'The day, as YYYY-MM-DD. Defaults to today.',
            },
            'location': {
                'type': 'string',
                'description': (
                    'Optional location name to narrow to. Leave it out to cover '
                    'every location the user can see.'
                ),
            },
        },
        'required': [],
    },
    handler=attendance_today,
    requires=(('record-attendance', 'view'),),
    scope=Scope.LOCATION,
    triggers=('attendance', 'present', 'absent', 'late', 'in', 'office',
              'today', 'headcount', 'turnout', 'who', 'site', 'location'),
))
