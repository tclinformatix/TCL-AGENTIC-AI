"""Leave across a workforce: who is away, what is outstanding, acting for others.

The HR view. Three of these read about other people and two write about them,
and both halves need the scoping rule to hold, for different reasons.

**Reading** goes to two different places on purpose. "Who is on leave today" is
answered from ``/api/dashboard/hr/leave/summary/``, not from the leave list,
because the dashboard provider gets two things right that a naive list query
does not:

* It matches by **overlap**, not containment. Somebody already away when the
  window opened is on leave today; the endpoint this replaced asked for leave
  whose start *and* end fell inside the period, and reported everybody on long
  leave as being at work.
* It counts only **employed** people. A resigned employee's old leave record is
  not a staffing fact, and the panel this comes from was listing retired
  directors under "Absent" every morning.

It also self-scopes through HRM's ``ScopeFilter``, which applies company *and*
location and cannot be asked not to -- and returns **403 rather than an empty
list** for a company the caller does not hold, because an empty list is
indistinguishable from "that company has nobody on leave", which is itself a
disclosure.

**Writing** is full parity with what HRM lets an HR user do: apply for leave on
an employee's behalf, and cancel it. One thing about that is worth knowing
before reading the code -- a request created this way sets ``created_by_hr``,
which **suppresses the line-manager and department-head approval stages
entirely** (``models.py:619,635``). Applying on somebody's behalf is therefore
not the same act as that person applying; it skips two layers of the chain. The
confirmation card says so, because an HR user clicking through a form has no
other way to find that out.
"""
from agent import links
from agent.interactions import (ON_SCREEN, Fact, Interaction, Kind, Option,
                                Stage, Variant)

from ..registry import Confirm, Scope, ToolSpec, register_tool
from ..results import empty, invalid, ok, proposed, unavailable
from ._http import (
    DAYS,
    END,
    LEAVE_TYPE,
    PERSON,
    POLICY_LIST,
    RETURNS,
    START,
    clean,
    days_between,
    get,
    name,
    number,
    patch,
    post,
    pretty_range,
    resolve_date,
    rows,
    value,
)

SUMMARY = '/api/dashboard/hr/leave/summary/'
MANAGE = '/api/service_leave_management/leave-management'

#: The dashboard feature, for the who-is-away panel. A different grant from the
#: leave module's own, and held by a different set of people -- an HR analyst
#: may have it without being able to approve anything.
DASHBOARD_FEATURE = 'hr-dashboard'
#: The leave module's HR surface.
FEATURE = 'employee-leave-management'


def _company(context):
    company_id = getattr(context, 'company_reference_id', None)
    if not company_id:
        return None, unavailable(
            "The user's company could not be determined, so leave cannot be "
            "looked up."
        )
    return company_id, None


# ---------------------------------------------------------------------------
# Who is away


def _breakdown(by_department):
    """``"\nBy department — Sales: 3, Ops: 1"``, or nothing.

    Accepts either shape HRM uses: a ``{label: count}`` mapping, which is what
    the leave summary builds, or a list of ``{label, count}`` rows, which is
    what most of the rest of the dashboard returns. Sorted by count so the
    departments actually short-staffed come first -- the reason anybody asks.
    """
    parts = []
    if isinstance(by_department, dict):
        pairs = list(by_department.items())
    elif isinstance(by_department, list):
        pairs = [
            (row.get('label') or row.get('department'),
             row.get('count') or row.get('value'))
            for row in by_department if isinstance(row, dict)
        ]
    else:
        return ''

    pairs = [(label, count) for label, count in pairs if label]
    pairs.sort(key=lambda pair: (-(number(pair[1]) or 0), str(pair[0])))
    parts = [f'{clean(label)}: {clean(count)}' for label, count in pairs[:6]]
    return '\nBy department — ' + ', '.join(parts) if parts else ''


def who_is_on_leave(arguments, context):
    """Everyone on approved leave on one day, at the caller's locations."""
    day, problem = resolve_date(arguments.get('date'))
    if problem:
        return invalid(problem)

    params = {}
    if day:
        params['as_of'] = day

    # One location only when the caller narrowed to one; otherwise the
    # dashboard's own scoping covers every site they may see. Passing a
    # location the executor did not sanction is not possible -- `location_ids`
    # is reserved, and what arrives here has already been intersected with the
    # snapshot.
    location_ids = list(getattr(context, 'location_ids', ()) or ())
    if len(location_ids) == 1:
        params['location'] = location_ids[0]

    payload = get(SUMMARY, context, params) or {}
    body = payload.get('data') if isinstance(payload.get('data'), dict) else payload
    if not isinstance(body, dict):
        return unavailable(
            'HRM returned a leave summary this assistant could not read.'
        )

    as_of = clean(body.get('as_of'), day or 'today')
    people = body.get('people') or []
    on_leave = body.get('on_leave_today')
    if on_leave is None:
        on_leave = len(people)

    if not on_leave:
        return empty(
            f'Nobody is on approved leave on {as_of}.',
            references=(links.approval_queue(),),
        )

    lines = []
    for person in people[:20]:
        if not isinstance(person, dict):
            continue
        lines.append(
            f"- {name(person, *PERSON, fallback='An employee')}"
            f" · {name(person, *LEAVE_TYPE, fallback='leave')}"
            f" · back {clean(value(person, *RETURNS))}"
        )
    more = f'\n(and {len(people) - 20} more)' if len(people) > 20 else ''

    # A mapping in HRM's own summary (``workforce.py`` builds
    # ``by_department[name] += 1``), but a list of rows in the shapes the rest
    # of the dashboard returns. Both are read rather than one being assumed,
    # because assuming the list is what silently dropped this whole line.
    breakdown = _breakdown(body.get('by_department'))

    upcoming = body.get('starting_within_7_days')
    tail = ''
    if upcoming:
        tail = f'\n{upcoming} more start within the next 7 days.'

    return ok(
        f'{on_leave} on approved leave on {as_of}:\n'
        + '\n'.join(lines) + more + breakdown + tail,
        data=body,
        references=(links.approval_queue(),),
    )


def team_leave_requests(arguments, context):
    """Leave requests across the caller's locations, filtered."""
    company_id, problem = _company(context)
    if problem:
        return problem

    params = {'company_id': company_id}
    if arguments.get('status'):
        params['status'] = str(arguments['status']).capitalize()
    for key in ('start_date', 'end_date'):
        if arguments.get(key):
            resolved, problem = resolve_date(arguments[key])
            if problem:
                return invalid(problem)
            params[key] = resolved
    if arguments.get('employee'):
        params['search'] = arguments['employee']

    location_ids = list(getattr(context, 'location_ids', ()) or ())
    if location_ids:
        # HRM's fetch already intersects with the caller's own locations, but
        # it also accepts this filter, and passing it is what makes a narrowed
        # question ("in Savar") actually narrow.
        params['location_ids'] = ','.join(str(i) for i in location_ids)

    payload = get(f'{MANAGE}/fetch/', context, params)
    found = rows(payload, 'requests')
    if found is None:
        return unavailable(
            'HRM returned a leave request list this assistant could not read.'
        )

    wanted = f" that are {params['status'].lower()}" if 'status' in params else ''
    if not found:
        return empty(
            f'There are no leave requests{wanted} for the locations this user '
            f'can see.',
            references=(links.approval_queue(),),
        )

    by_status = {}
    for row in found:
        key = clean(row.get('status'), 'unknown').lower()
        by_status[key] = by_status.get(key, 0) + 1
    tally = ', '.join(f'{count} {label}' for label, count in sorted(by_status.items()))

    lines = [
        f"- {name(row, *PERSON, fallback='An employee')}"
        f" · {name(row, *LEAVE_TYPE, fallback='Leave')}"
        f" · {pretty_range(value(row, *START), value(row, *END))}"
        f" · {clean(value(row, *DAYS))} day(s)"
        f" · {clean(row.get('status'))}"
        for row in found[:20]
    ]
    more = f'\n(and {len(found) - 20} more)' if len(found) > 20 else ''

    return ok(
        f'{len(found)} leave request(s){wanted} — {tally}:\n'
        + '\n'.join(lines) + more,
        data=found,
        references=(links.approval_queue(),),
    )


# ---------------------------------------------------------------------------
# Applying for somebody else


def _eligible_policies(context, employee_id):
    try:
        payload = get(f'{MANAGE}/eligible-leave-policies/', context,
                      {'employee_id': employee_id})
    except Exception:
        return None, (
            'The leave types available to that employee could not be read, so '
            'this cannot be set up.'
        )
    found = rows(payload, *POLICY_LIST)
    if found is None:
        return None, (
            'The leave types available to that employee could not be read, so '
            'this cannot be set up.'
        )
    choices = [
        {'id': str(row.get('id')), 'label': name(row, 'leave_type', 'name',
                                                 fallback='')}
        for row in found
        if isinstance(row, dict) and row.get('id')
    ]
    choices = [c for c in choices if c['label'] and c['label'] != '—']
    if not choices:
        return None, (
            'That employee has no leave types available to them, so there is '
            'nothing to apply for on their behalf.'
        )
    return choices, None


def apply_leave_for_employee_preview(arguments, context):
    """Work out what this would be for the named employee, and ask."""
    employee_id = (arguments.get('employee_id_ref') or '').strip()
    if not employee_id:
        return invalid(
            'No employee was named. Ask the user whose leave this is, by their '
            'employee id, then call this again.'
        )

    start, problem = resolve_date(arguments.get('start_date'))
    if problem:
        return invalid(problem)
    if not start:
        return invalid(
            'No start date was given. Ask which day the leave starts and call '
            'this again with start_date as YYYY-MM-DD.'
        )
    end, problem = resolve_date(arguments.get('end_date'), default=start)
    if problem:
        return invalid(problem)
    if days_between(start, end) is None:
        return invalid(
            f'The leave would end ({end}) before it starts ({start}). Ask for '
            f'the correct dates.'
        )

    choices, problem = _eligible_policies(context, employee_id)
    if problem:
        return unavailable(problem)

    policy_id = str(arguments.get('leave_policy_id') or '')
    chosen = next((c for c in choices if c['id'] == policy_id), None)
    if chosen is None and arguments.get('leave_type'):
        needle = str(arguments['leave_type']).strip().lower()
        matches = [c for c in choices if needle in c['label'].lower()]
        chosen = matches[0] if len(matches) == 1 else None

    if chosen is None:
        return proposed(
            'Nothing has been applied for. You do not know what the choices '
            'are. The user has been shown the real list on screen and will tap '
            'one. Ask which kind they mean, in one short sentence. Do NOT list, '
            'name, guess or give examples of any leave type.',
            Interaction(
                kind=Kind.CHOICE,
                title='Which kind of leave?',
                summary=f'{employee_id} · {pretty_range(start, end)}',
                options=tuple(Option(c['id'], c['label']) for c in choices),
                stage=Stage.PREVIEW,
                option_argument='leave_policy_id',
                arguments={
                    'employee_id_ref': employee_id,
                    'start_date': start,
                    'end_date': end,
                    'reason': arguments.get('reason') or '',
                },
            ),
        )

    try:
        preview = get(f'{MANAGE}/leave-request-preview/', context, {
            'employee_id': employee_id,
            'leave_policy_id': chosen['id'],
            'leave_start_date': start,
            'leave_end_date': end,
        }) or {}
    except Exception:
        return unavailable(
            'The details of this leave request could not be worked out, so it '
            'has not been set up.'
        )

    body = preview.get('data') if isinstance(preview.get('data'), dict) else preview
    if body.get('can_submit') is False:
        return ok(
            f"This cannot be submitted: "
            f"{clean(body.get('blocking_reason'), 'the request is not valid')}. "
            f"Nothing has been created.",
            note='Tell the user exactly this reason.',
            data=body,
            references=(links.approval_queue(),),
        )

    facts = [
        Fact('Employee', employee_id),
        Fact('Leave type', chosen['label']),
        Fact('Dates', pretty_range(start, end)),
    ]
    if body.get('leave_days') is not None:
        facts.append(Fact('Working days used',
                          f"{number(body.get('leave_days')):g}", emphasis=True))

    warnings = [
        # The consequence an HR user has no other way to discover. Filing on
        # somebody's behalf is not the same act as them filing: HRM sets
        # created_by_hr, which suppresses the line-manager and department-head
        # stages of the approval chain entirely.
        'Filed on their behalf, this skips the line manager and department '
        'head stages and goes straight to the signatory layers.',
    ]
    for year in body.get('years') or []:
        if isinstance(year, dict) and year.get('fits') is False:
            warnings.append(f"Not enough balance in {year.get('year')}.")

    return proposed(
        'Nothing has been applied for. ' + ON_SCREEN + ' Do NOT say it is '
        'submitted.',
        Interaction(
            kind=Kind.CONFIRM,
            title=f'Apply for leave on behalf of {employee_id}?',
            summary=f"{chosen['label']} · {pretty_range(start, end)}",
            facts=tuple(facts),
            warnings=tuple(warnings),
            options=(Option('submit', 'Submit request', Variant.PRIMARY),),
            references=(links.approval_queue(),),
            arguments={
                'employee_id_ref': employee_id,
                'leave_policy_id': chosen['id'],
                'start_date': start,
                'end_date': end,
                'reason': arguments.get('reason') or '',
            },
        ),
        data=body,
    )


def apply_leave_for_employee(arguments, context):
    """Create it. Reached only from a confirmed card."""
    data = {
        'employee': arguments.get('employee_id_ref'),
        'leave_policy': arguments.get('leave_policy_id'),
        'leave_start_date': arguments.get('start_date'),
        'leave_end_date': arguments.get('end_date'),
    }
    if arguments.get('reason'):
        data['leave_reason'] = arguments['reason']

    payload = post(f'{MANAGE}/create/', context, data) or {}
    body = payload.get('data') if isinstance(payload.get('data'), dict) else payload

    return ok(
        f"Leave request created for {clean(arguments.get('employee_id_ref'))}. "
        f"It is now pending approval.",
        data=body,
        references=links.references(
            links.leave_request(body.get('id'), 'Open the request'),
            links.approval_queue(),
        ),
    )


# ---------------------------------------------------------------------------
# Cancelling somebody else's


def cancel_leave_for_employee_preview(arguments, context):
    request_id = arguments.get('leave_request_id')
    if not request_id:
        return invalid(
            'No leave request was named. Show the user the list first, then '
            'call this with the id of the one they mean.'
        )

    try:
        payload = get(f'{MANAGE}/{request_id}/detail/', context) or {}
    except Exception:
        return unavailable(
            'That leave request could not be read, so nothing has been '
            'cancelled.'
        )

    body = payload.get('data') if isinstance(payload.get('data'), dict) else payload
    status = clean(body.get('status'))
    employee = name(body, 'employee_name', 'employee', fallback='the employee')

    if status.lower() != 'pending':
        return ok(
            f'That request is {status}, and only a pending request can be '
            f'cancelled. Nothing has been changed.',
            note='Tell the user this.',
            data=body,
            references=links.references(links.leave_request(request_id)),
        )

    return proposed(
        'Nothing has been cancelled yet. ' + ON_SCREEN + ' Do NOT say it is '
        'cancelled.',
        Interaction(
            kind=Kind.CONFIRM,
            title=f"Cancel {employee}'s leave request?",
            summary=pretty_range(body.get('leave_start_date'),
                                 body.get('leave_end_date')),
            facts=(
                Fact('Employee', employee),
                Fact('Leave type', name(body, 'leave_policy', 'leave_type_name',
                                        fallback='Leave')),
                Fact('Days', clean(body.get('leave_days'))),
            ),
            warnings=('The employee will be told. This cannot be undone.',),
            options=(Option('cancel_request', 'Cancel it', Variant.DANGER),),
            references=links.references(links.leave_request(request_id)),
            arguments={'leave_request_id': request_id},
        ),
        data=body,
    )


def cancel_leave_for_employee(arguments, context):
    """Cancel it. Reached only from a confirmed card."""
    request_id = arguments.get('leave_request_id')
    patch(f'{MANAGE}/{request_id}/cancel/', context, {})
    return ok(
        'Leave request cancelled. The employee has been notified.',
        data={'leave_request_id': request_id},
        references=links.references(links.approval_queue()),
    )


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

register_tool(ToolSpec(
    name='who_is_on_leave',
    description=(
        "List who is away on approved leave on a given day, for the locations "
        "the user can see. Use this when they ask who is on leave, who is off, "
        "who is away today or tomorrow, or on a particular date."
    ),
    summary='Show who is on leave on a given day',
    parameters={
        'type': 'object',
        'properties': {
            'date': {
                'type': 'string',
                'description': (
                    'The day, as YYYY-MM-DD. "today" and "tomorrow" also work. '
                    'Defaults to today.'
                ),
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
    handler=who_is_on_leave,
    requires=((DASHBOARD_FEATURE, 'view'),),
    scope=Scope.LOCATION,
    triggers=('who', 'leave', 'away', 'off', 'absent', 'out', 'today',
              'tomorrow', 'holiday', 'vacation'),
    phrases=('who is on leave', 'who is off', 'who is away', 'on leave today',
             'on leave tomorrow', 'anyone on leave', 'who is out'),
    denied_hint=(
        'You do not have access to the HR dashboard, which is where the '
        "who-is-away figures come from. Your Nexora administrator can grant you "
        'hr-dashboard:view.'
    ),
))

register_tool(ToolSpec(
    name='team_leave_requests',
    description=(
        "List leave requests across the employees the user can see, with their "
        "status. Use this when they ask which leave requests are pending, what "
        "leave has been applied for, or about one employee's leave."
    ),
    summary="List employees' leave requests and their status",
    parameters={
        'type': 'object',
        'properties': {
            'status': {
                'type': 'string',
                'enum': ['pending', 'approved', 'rejected', 'cancelled'],
                'description': 'Only requests with this status.',
            },
            'employee': {
                'type': 'string',
                'description': "One employee, by name or employee id.",
            },
            'start_date': {
                'type': 'string',
                'description': 'Only leave starting on or after this date.',
            },
            'end_date': {
                'type': 'string',
                'description': 'Only leave starting on or before this date.',
            },
            'location': {
                'type': 'string',
                'description': 'Optional location name to narrow to.',
            },
        },
        'required': [],
    },
    handler=team_leave_requests,
    requires=((FEATURE, 'view'),),
    scope=Scope.LOCATION,
    triggers=('leave', 'requests', 'pending', 'applied', 'team', 'employees',
              'staff', 'outstanding', 'status'),
    # No bare 'pending leave': it matches any sentence containing both words,
    # including "approve all my pending leave", which is an action and belongs
    # to `bulk_leave_decision`. A phrase naming a topic must not outrank one
    # naming what the user wants done.
    phrases=('which leaves are pending', 'leave requests',
             'outstanding requests', 'applied for leave', 'team leave',
             'pending leave requests', 'leaves are pending'),
    denied_hint=(
        'You do not have access to other employees\' leave requests. Your '
        'Nexora administrator can grant you employee-leave-management:view.'
    ),
))

register_tool(ToolSpec(
    name='apply_leave_for_employee',
    description=(
        "Start a leave request on behalf of another employee. Use this only "
        "when the user is applying for somebody else's leave and has named that "
        "employee. For their own leave, use apply_for_leave.\n\n"
        "This does NOT submit anything on its own. It shows the user the "
        "details and asks them to confirm."
    ),
    summary="Apply for leave on an employee's behalf (you confirm first)",
    parameters={
        'type': 'object',
        'properties': {
            'employee_id_ref': {
                'type': 'string',
                'description': "The employee's id, e.g. TCL10104.",
            },
            'start_date': {
                'type': 'string',
                'description': 'First day of leave, as YYYY-MM-DD.',
            },
            'end_date': {
                'type': 'string',
                'description': 'Last day of leave. Leave out for a single day.',
            },
            'leave_type': {
                'type': 'string',
                'description': 'The kind of leave, if the user said which.',
            },
            'reason': {
                'type': 'string',
                'description': 'The reason, if the user gave one.',
            },
        },
        'required': ['employee_id_ref', 'start_date'],
    },
    handler=apply_leave_for_employee,
    preview=apply_leave_for_employee_preview,
    requires=((FEATURE, 'create'),),
    scope=Scope.LOCATION,
    mutating=True,
    confirm=Confirm.ALWAYS,
    triggers=('apply', 'leave', 'behalf', 'for', 'employee', 'book', 'file'),
    phrases=('on behalf of', 'apply for leave for', 'leave for tcl',
             'book leave for', 'file leave for'),
    denied_hint=(
        'You do not have permission to create leave requests for other '
        'employees. Your Nexora administrator can grant you '
        'employee-leave-management:create.'
    ),
))

register_tool(ToolSpec(
    name='cancel_leave_for_employee',
    description=(
        "Cancel another employee's pending leave request. Use this only when "
        "the user is cancelling somebody else's leave and has named which "
        "request. For their own, use cancel_my_leave.\n\n"
        "This does NOT cancel anything on its own. It shows the user the "
        "request and asks them to confirm."
    ),
    summary="Cancel an employee's leave request (you confirm first)",
    parameters={
        'type': 'object',
        'properties': {
            'leave_request_id': {
                'type': 'integer',
                'description': 'Which request, by the id shown in the leave list.',
            },
        },
        'required': ['leave_request_id'],
    },
    handler=cancel_leave_for_employee,
    preview=cancel_leave_for_employee_preview,
    requires=((FEATURE, 'cancel'),),
    scope=Scope.LOCATION,
    mutating=True,
    confirm=Confirm.ALWAYS,
    triggers=('cancel', 'withdraw', 'leave', 'employee', 'request', 'revoke'),
    phrases=('cancel the leave for', "cancel rahim's", 'withdraw the request',
             'cancel their leave'),
    denied_hint=(
        'You do not have permission to cancel other employees\' leave. Your '
        'Nexora administrator can grant you employee-leave-management:cancel.'
    ),
))
