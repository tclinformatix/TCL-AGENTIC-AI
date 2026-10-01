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
from ..results import empty, invalid, layout, ok, proposed, unavailable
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
    this_year,
    value,
)
from ._people import find_employees, label as employee_label, looks_like_id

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
        display=layout(
            title=f'Leave requests{wanted}',
            facts=[('Requests', len(found))],
            columns=('Employee', 'Leave type', 'Dates', 'Days', 'Status'),
            align=('', '', '', 'right', ''),
            rows=[
                (name(row, *PERSON, fallback='An employee'),
                 name(row, *LEAVE_TYPE, fallback='Leave'),
                 pretty_range(value(row, *START), value(row, *END)),
                 clean(value(row, *DAYS)), clean(row.get('status')))
                for row in found
            ],
        ) if len(found) > 1 else None,
        # The ids are what cancel_leave_for_employee and the approve/reject
        # tools take, and the lines above do not carry them -- asked to cancel
        # "TCL10104's leave", the model passed 10104, the employee's number.
        note=(
            'Leave request ids, in the order listed above: '
            + ', '.join(clean(row.get('id')) for row in found[:20])
            + '. To act on one of these requests pass ITS id from this list -- '
              'never an employee id. Do not show these ids to the user.'
        ),
    )


# ---------------------------------------------------------------------------
# Somebody else's balance

BALANCES = '/api/service_leave_management/employee-leave-balances/fetch/'
#: HRM's own feature for the employee leave balance screen.
BALANCE_FEATURE = 'leave-balance'


def _days(value):
    amount = number(value)
    return '—' if amount is None else f'{amount:g}'


def employee_leave_balance(arguments, context):
    """Another employee's leave balance, by type -- what HR asks for.

    ``leave_balance`` answers only for the caller, by design: it takes no
    employee and HRM derives one from the token. So "what is Rahim's leave
    balance?" had no tool at all, and an HR user was told theirs.

    HRM's balance list does the scoping -- it returns only employees in the
    caller's own companies and locations -- and the matching, by name or id.
    """
    company_id, problem = _company(context)
    if problem:
        return problem

    who = (arguments.get('employee') or '').strip()
    if not who:
        return invalid(
            'No employee was named. Ask whose leave balance they want -- a '
            'name or an employee id -- then call this again.'
        )
    year = arguments.get('year') or this_year()

    params = {'company_id': company_id, 'year': year, 'page_size': 100}
    if looks_like_id(who):
        params['employee_id'] = who
    else:
        params['search'] = who

    payload = get(BALANCES, context, params)
    found = rows(payload, 'balances')
    if found is None:
        return unavailable(
            'HRM returned a leave balance list this assistant could not read.'
        )

    by_employee = {}
    for row in found:
        person = row.get('employee') if isinstance(row.get('employee'), dict) else {}
        key = str(person.get('employee_id') or '')
        if not key:
            continue
        # `search` also matches the leave type and the year, so "annual" would
        # return everybody. Only rows whose *employee* matches are this
        # person's.
        if 'search' in params:
            haystack = f"{person.get('employee_full_name') or ''} {key}".casefold()
            if not all(part in haystack for part in who.casefold().split()):
                continue
        by_employee.setdefault(key, {'person': person, 'rows': []})['rows'].append(row)

    if not by_employee:
        return empty(
            f'No leave balance for {year} was found for "{who}" among the '
            f'employees this user can see.',
            note='It may be a different spelling, a different year, or an '
                 'employee outside their locations. Ask for the employee id.',
            references=(links.balances(),),
        )

    if len(by_employee) > 1:
        listing = '\n'.join(
            f"- {clean(entry['person'].get('employee_full_name'))} "
            f"({key}, {clean(entry['person'].get('employee_department'))})"
            for key, entry in sorted(by_employee.items())[:15]
        )
        return ok(
            f'{len(by_employee)} employees match "{who}":\n{listing}',
            note='Ask which one they mean, then call this again with that '
                 'employee id. Do not report a balance yet.',
            references=(links.balances(),),
        )

    key, entry = next(iter(by_employee.items()))
    person = entry['person']
    lines, total_left = [], 0.0
    for row in entry['rows']:
        policy = row.get('leave_policy') if isinstance(row.get('leave_policy'), dict) else {}
        entitled = number(row.get('leave_balance'))
        used = number(row.get('total_used_days'))
        carried = number(row.get('carry_forward_balance'))
        remaining = number(row.get('available_balance'))
        if remaining is not None:
            total_left += remaining
        parts = [f"{clean(policy.get('leave_type'), 'Leave')}:"]
        if remaining is not None:
            parts.append(f'{remaining:g} left')
        if entitled is not None:
            parts.append(f'of {entitled:g}')
        if carried:
            parts.append(f'(+{carried:g} carried forward)')
        if used is not None:
            parts.append(f'({used:g} used)')
        lines.append(' '.join(parts))

    return ok(
        f"Leave balance for {clean(person.get('employee_full_name'))} ({key}) "
        f"in {year} — {total_left:g} days remaining in total:\n"
        + '\n'.join(f'- {line}' for line in lines),
        note='These are this employee\'s figures, not the user\'s own. Days '
             'awaiting approval are not deducted here.',
        data=entry['rows'],
        display=layout(
            title=f"Leave balance — {clean(person.get('employee_full_name'))} ({key})",
            facts=[('Year', year), ('Remaining', f'{total_left:g} days')],
            columns=('Leave type', 'Left', 'Entitled', 'Used', 'Carried'),
            align=('left', 'right', 'right', 'right', 'right'),
            rows=[
                [clean((row.get('leave_policy') or {}).get('leave_type'), 'Leave'),
                 _days(row.get('available_balance')), _days(row.get('leave_balance')),
                 _days(row.get('total_used_days')),
                 _days(row.get('carry_forward_balance'))]
                for row in entry['rows']
            ],
        ),
        references=(links.balances(),),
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


def _resolve_employee(arguments, context, tool_arguments, title):
    """``(employee_id, result)`` -- exactly one is set.

    Takes an id as given, and turns a name into one. Several matches become a
    choice card rather than a guess: applying somebody's leave to the wrong
    Rahim is not a mistake a confirmation card reliably catches, because the
    card would say "Rahim" too.
    """
    given = (arguments.get('employee_id_ref') or arguments.get('employee') or '').strip()
    if not given:
        return None, invalid(
            'No employee was named. Ask the user whose leave this is -- their '
            'name or employee id -- then call this again.'
        )
    if arguments.get('employee_id_ref') and looks_like_id(given):
        return given, None

    company_id, problem = _company(context)
    if problem:
        return None, problem
    found, problem = find_employees(context, given, company_id)
    if problem:
        # The id is still usable if that is what was typed: the employee list
        # needs its own permission, and applying leave must not depend on it.
        if looks_like_id(given):
            return given, None
        return None, unavailable(problem)
    if not found:
        if looks_like_id(given):
            return given, None
        return None, invalid(
            f'No active employee matching "{given}" was found among the '
            f'employees this user can see.',
            note='Tell the user this and ask for the employee id or full name.',
        )
    if len(found) == 1:
        return str(found[0]['employee_id']), None

    return None, proposed(
        'Nothing has been done. More than one employee matches, and the user '
        'has been shown them on screen to pick from. Ask which one they mean, '
        'in one short sentence. Do NOT name or guess one.',
        Interaction(
            kind=Kind.CHOICE,
            title=title,
            summary=f'Matching "{given}"',
            options=tuple(
                Option(str(row['employee_id']), employee_label(row)) for row in found
            ),
            stage=Stage.PREVIEW,
            option_argument='employee_id_ref',
            arguments=tool_arguments,
        ),
    )


def apply_leave_for_employee_preview(arguments, context):
    """Work out what this would be for the named employee, and ask."""
    employee_id, result = _resolve_employee(
        arguments, context,
        {key: arguments.get(key) or '' for key in
         ('start_date', 'end_date', 'leave_type', 'reason')},
        title='Which employee is this leave for?',
    )
    if result is not None:
        return result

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


def _pending_request_of(arguments, context):
    """The id of the one pending request this names, or a result to return."""
    who = clean(arguments.get('employee'))
    if not who:
        return invalid(
            'Neither a leave request nor an employee was named.',
            note='Ask whose leave request should be cancelled.',
        )

    company_id, problem = _company(context)
    if problem:
        return problem
    params = {'company_id': company_id, 'status': 'Pending', 'search': who}
    try:
        found = rows(get(f'{MANAGE}/fetch/', context, params), 'requests')
    except Exception:
        found = None
    if found is None:
        return unavailable(
            'The pending leave requests could not be read, so nothing has been '
            'cancelled.'
        )

    if arguments.get('date'):
        wanted, problem = resolve_date(arguments['date'])
        if problem:
            return invalid(problem)
        on_that_day = [
            row for row in found
            if str(value(row, *START))[:10] <= wanted <= str(value(row, *END))[:10]
        ]
        found = on_that_day or found

    if not found:
        return empty(
            f'{who} has no pending leave request, so there is nothing to cancel. '
            f'Only a pending request can be cancelled.'
        )
    if len(found) == 1:
        return found[0].get('id')

    return proposed(
        'Nothing has been cancelled. The user is being shown the pending '
        'requests to choose from. Ask which one they mean.',
        Interaction(
            kind=Kind.CHOICE,
            title='Which request should be cancelled?',
            options=tuple(
                Option(
                    str(row.get('id')),
                    f"{name(row, *PERSON, fallback='Employee')} · "
                    f"{name(row, *LEAVE_TYPE, fallback='Leave')} · "
                    f"{pretty_range(value(row, *START), value(row, *END))}",
                )
                for row in found[:12]
            ),
            # Picking one shows its details for confirmation.
            stage=Stage.PREVIEW,
            option_argument='leave_request_id',
        ),
    )


def cancel_leave_for_employee_preview(arguments, context):
    request_id = arguments.get('leave_request_id')
    if not request_id:
        # "Cancel TCL10104's leave" names a person, not a request. Their
        # pending requests are looked up and, when there is more than one, the
        # user picks -- the model is never left to produce an id it was not
        # given, which is how the employee's own number got sent as one.
        picked = _pending_request_of(arguments, context)
        if not isinstance(picked, (int, str)):
            return picked
        request_id = picked

    try:
        payload = get(f'{MANAGE}/{request_id}/detail/', context) or {}
    except Exception:
        return unavailable(
            'That leave request could not be read, so nothing has been '
            'cancelled.',
            note='If the id did not come from the leave list, call this again '
                 'with the employee instead of an id.',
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
    name='employee_leave_balance',
    description=(
        "Read ANOTHER employee's leave balance by leave type — remaining, "
        "entitled, used and carried forward. Use this when HR or a manager "
        "asks about somebody else's leave balance, by that person's name or "
        "employee id. For the user's own balance, use leave_balance."
    ),
    summary="Check another employee's leave balance",
    parameters={
        'type': 'object',
        'properties': {
            'employee': {
                'type': 'string',
                'description': (
                    "The employee's name as the user said it, or their "
                    "employee id (e.g. TCL10104)."
                ),
            },
            'year': {
                'type': 'integer',
                'description': 'The leave year. Defaults to the current year.',
            },
        },
        'required': ['employee'],
    },
    handler=employee_leave_balance,
    requires=((BALANCE_FEATURE, 'view'),),
    scope=Scope.LOCATION,
    triggers=('balance', 'leave', 'remaining', 'left', 'employee', 'entitlement'),
    phrases=('leave balance of', 'leave balance for', "'s leave balance",
             'his leave balance', 'her leave balance', 'their leave balance',
             'how many leave days does', 'how much leave does'),
    denied_hint=(
        "You do not have permission to see other employees' leave balances. "
        "Your Nexora administrator can grant you leave-balance:view."
    ),
))

register_tool(ToolSpec(
    name='apply_leave_for_employee',
    description=(
        "Start a leave request on behalf of another employee -- what HR does "
        "when somebody cannot apply themselves. Use this whenever the user is "
        "applying for somebody else's leave and has named that person, by "
        "name or by employee id. For their own leave, use apply_for_leave.\n\n"
        "This does NOT submit anything on its own. It shows the user the "
        "details and asks them to confirm."
    ),
    summary="Apply for leave on an employee's behalf (you confirm first)",
    parameters={
        'type': 'object',
        'properties': {
            'employee': {
                'type': 'string',
                'description': (
                    "Whose leave it is: the employee's name as the user said "
                    "it, or their employee id (e.g. TCL10104). A name is "
                    "looked up for you; never invent an id."
                ),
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
        'required': ['employee', 'start_date'],
    },
    handler=apply_leave_for_employee,
    preview=apply_leave_for_employee_preview,
    requires=((FEATURE, 'create'),),
    scope=Scope.LOCATION,
    mutating=True,
    confirm=Confirm.ALWAYS,
    triggers=('apply', 'leave', 'behalf', 'for', 'employee', 'book', 'file'),
    phrases=('on behalf of', 'apply for leave for', 'leave for tcl',
             'book leave for', 'file leave for', 'apply leave for',
             'leave on behalf', 'his leave', 'her leave', 'their leave'),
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
                'description': (
                    'The request id, ONLY if a leave list in this conversation '
                    'gave it. Never an employee id. Leave it out otherwise and '
                    'pass employee instead.'
                ),
            },
            'employee': {
                'type': 'string',
                'description': (
                    'Whose request: their employee id (TCL10104) or name, as '
                    'the user said it. Their pending requests are looked up.'
                ),
            },
            'date': {
                'type': 'string',
                'description': 'A date the leave covers, if the user gave one.',
            },
        },
        'required': [],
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
