"""An employee's own leave: what they have, what they asked for, and asking.

Everything here is about the caller and nobody else. HRM's
``employee-leave-request`` endpoints answer only about ``request.user``, so
there is no subject argument to get wrong and nothing an argument could widen --
which is what ``Scope.SELF`` means.

These are built on HRM's **v2** router (``/employee-leave-request/``), not the
older ``/employee/`` paths, and the difference is not cosmetic. The legacy
employee cancel does not cancel: it calls ``leave_request.delete()`` and
destroys the row and its audit trail. An assistant offering "cancel my leave"
against that endpoint would be offering to erase the record of a request having
existed, which is not what anybody means by cancelling, and is not recoverable.

The two write tools follow the two-phase contract in
:mod:`agent.tools.registry`: the model's call runs the ``preview``, which builds
a card; the ``handler`` runs later, from a click. The preview for applying is
HRM's own ``leave-request-preview`` endpoint, which is worth knowing about
because it removes the usual objection to confirmation dialogs -- that they
restate the request without adding information. This one adds a great deal: the
real day count with the company's holidays applied, the balance for each
calendar year the leave touches, and whether it will be rejected on submission
and why. The card says what will actually happen, because HRM computed it.
"""
from agent import links
from agent.interactions import (ON_SCREEN, Fact, Interaction, Kind, Option,
                                Stage, Variant)

from ..registry import Confirm, Scope, ToolSpec, register_tool
from ..results import empty, invalid, ok, proposed, unavailable
from ._http import (
    LEAVE_TYPE,
    POLICY_LIST,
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
)

BASE = '/api/service_leave_management/employee-leave-request'

#: Every tool here rides on one HRM feature, which every employee holds by
#: default (`manage_permissions/constants.py`: 'my-leave-requests' with view,
#: create, update, cancel, export). Named once so a drift is a one-line fix.
FEATURE = 'my-leave-requests'

YEAR_PARAM = {
    'type': 'integer',
    'description': 'Calendar year, e.g. 2026. Defaults to the current year.',
}


# ---------------------------------------------------------------------------
# Reading


def leave_balance(arguments, context):
    """How much leave the caller has left, by type."""
    year = arguments.get('year') or this_year()
    payload = get(f'{BASE}/leave-balance/', context, {'year': year})

    found = rows(payload, 'balances')
    if found is None:
        return unavailable(
            "HRM returned a leave balance response this assistant could not read. "
            "Tell the user the balance could not be retrieved."
        )
    if not found:
        return empty(
            f"The user has no leave balance records for {year}. This usually means "
            f"no balance has been opened for them yet, not that they have zero days.",
            references=(links.my_balance(),),
        )

    lines, total_left = [], 0.0
    for row in found:
        label = name(row, *LEAVE_TYPE, fallback='Leave')
        entitled = number(row.get('annual_leave_entitlement')
                          or row.get('total_days') or row.get('entitled_days'))
        used = number(row.get('total_used_days') or row.get('used_days'))
        remaining = number(row.get('usable_leave_days'))
        if remaining is None:
            remaining = number(row.get('current_leave_balance')
                               or row.get('leave_balance')
                               or row.get('remaining_days'))
        carried = number(row.get('carry_forward_balance'))
        pending = number(row.get('pending_leave_days'))

        if remaining is None and entitled is not None and used is not None:
            # Computed here rather than left to the model. A model asked to
            # subtract two numbers will usually be right, and "usually" is not
            # a property anyone wants in a leave balance.
            remaining = entitled - used + (carried or 0)

        if remaining is not None:
            total_left += remaining

        parts = [label + ':']
        if remaining is not None:
            parts.append(f'{remaining:g} left')
        if entitled is not None:
            parts.append(f'of {entitled:g}')
        if carried:
            parts.append(f'(+{carried:g} carried forward)')
        if used is not None:
            parts.append(f'({used:g} used)')
        if pending:
            # A pending request is a hard reservation in HRM's arithmetic, so
            # somebody reading "9 left" while 3 days await approval is reading
            # a number they cannot all spend.
            parts.append(f'({pending:g} awaiting approval)')
        lines.append(' '.join(parts))

    return ok(
        f'Leave balance for {year} — {total_left:g} days remaining in total:\n'
        + '\n'.join(f'- {line}' for line in lines),
        data=found,
        references=(links.my_balance(), links.apply_form()),
    )


def my_leave_requests(arguments, context):
    """The caller's own leave requests."""
    params = {}
    if arguments.get('status'):
        # HRM stores these capitalised ('Pending'), and filters on an exact
        # match. The schema offers lowercase because that is what a model
        # writes; the translation belongs here, not in a prompt.
        params['status'] = str(arguments['status']).capitalize()
    for key in ('start_date', 'end_date'):
        if arguments.get(key):
            resolved, problem = resolve_date(arguments[key])
            if problem:
                return invalid(problem)
            params[key] = resolved

    payload = get(f'{BASE}/fetch/', context, params)

    found = rows(payload, 'requests')
    if found is None:
        return unavailable(
            "HRM returned a leave request list this assistant could not read. "
            "Tell the user their requests could not be retrieved."
        )

    wanted = f" with status {params['status'].lower()}" if 'status' in params else ''
    if not found:
        return empty(
            f'The user has no leave requests{wanted}.',
            references=(links.my_requests(), links.apply_form()),
        )

    by_status = {}
    for row in found:
        key = clean(row.get('status'), 'unknown').lower()
        by_status[key] = by_status.get(key, 0) + 1
    tally = ', '.join(f'{count} {label}' for label, count in sorted(by_status.items()))

    lines, chips = [], []
    for row in found[:15]:
        lines.append(
            f"- #{clean(row.get('id'))}: "
            f"{name(row, *LEAVE_TYPE, fallback='Leave')}, "
            f"{pretty_range(row.get('leave_start_date'), row.get('leave_end_date'))}, "
            f"{clean(row.get('leave_days') or row.get('total_days'))} day(s), "
            f"{clean(row.get('status'))}"
        )
    more = f'\n(and {len(found) - 15} more)' if len(found) > 15 else ''

    # One deep link per request only when there are few enough for a rail of
    # chips to be a help rather than a wall. Past that the list page is the
    # better destination, and the assistant says so.
    if len(found) <= 3:
        chips = [
            links.my_request(
                row.get('id'),
                label=name(row, *LEAVE_TYPE, fallback='Request'),
            )
            for row in found
        ]

    return ok(
        f'{len(found)} leave request(s){wanted} — {tally}:\n'
        + '\n'.join(lines) + more,
        data=found,
        references=links.references(*chips, links.my_requests()),
    )


def leave_types(arguments, context):
    """Which kinds of leave the caller may actually take right now.

    ``?leave=true`` is HRM's *eligible* policy list, not the company's whole
    catalogue, and the difference matters: it applies the earned-leave service
    requirement and the special-leave rule (special leave is only offered when
    no ordinary leave remains). Listing every configured type instead would
    have the assistant telling a new joiner about an earned-leave policy they
    will not qualify for for another eight months.
    """
    payload = get(f'{BASE}/utils/', context, {'leave': 'true'})

    found = rows(payload, *POLICY_LIST)
    if found is None:
        return unavailable(
            "HRM returned a leave type list this assistant could not read."
        )
    if not found:
        return empty(
            "No leave types are available to the user at the moment. Either none "
            "are configured for their company, or they are not yet eligible for "
            "any. They should ask their HR administrator.",
            references=(links.policies(),),
        )

    lines = []
    for row in found:
        if isinstance(row, str):
            lines.append(f'- {row}')
            continue
        label = name(row, 'leave_type', 'name', 'leave_type_name', fallback='Leave')
        days = row.get('leave_days_per_year') or row.get('total_days')
        paid = row.get('is_paid')
        detail = []
        if days:
            detail.append(f'{clean(days)} days per year')
        if paid is False:
            detail.append('unpaid')
        lines.append(f'- {label}' + (f" ({', '.join(detail)})" if detail else ''))

    return ok(
        'Leave types the user can take:\n' + '\n'.join(lines),
        data=found,
        references=(links.apply_form(),),
    )


# ---------------------------------------------------------------------------
# Applying -- preview, then commit


def _policy_choices(context):
    """``(choices, problem)`` -- the leave types this person may pick from.

    Fetched rather than taken from an argument, because the model does not know
    HRM's policy ids and a model that guesses one applies for the wrong kind of
    leave. The name it was given is matched against this list.
    """
    try:
        payload = get(f'{BASE}/utils/', context, {'leave': 'true'})
    except Exception:
        return None, (
            "The list of leave types could not be read, so this cannot be set "
            "up. Tell the user to try again shortly."
        )

    found = rows(payload, *POLICY_LIST)
    if found is None:
        # Not `or []`. "I could not read the response" and "you have no leave
        # types" are different facts, and collapsing the first into the second
        # is what told somebody with three leave types to go and speak to their
        # HR administrator. An unreadable response is an outage; say so.
        return None, (
            "The list of leave types could not be read, so this cannot be set "
            "up. Tell the user to try again shortly."
        )

    choices = []
    for row in found:
        if not isinstance(row, dict):
            continue
        policy_id = row.get('id') or row.get('leave_policy_id')
        label = name(row, 'leave_type', 'name', 'leave_type_name', fallback='')
        if policy_id and label and label != '—':
            choices.append({'id': str(policy_id), 'label': label})

    if not choices:
        return None, (
            "The user has no leave types available to them, so there is nothing "
            "to apply for. Tell them to speak to their HR administrator."
        )
    return choices, None


def _by_id(choices, policy_id):
    if not policy_id:
        return None
    wanted = str(policy_id)
    return next((c for c in choices if c['id'] == wanted), None)


def reason_of(arguments):
    return (arguments or {}).get('reason') or ''


def _match_policy(choices, wanted):
    """The policy whose name the user meant, or ``None``.

    Substring, case-insensitive, and a single match only. "Sick" finds "Sick
    Leave"; an ambiguous word matches nothing and the user is asked to choose
    from a list, which is the right outcome -- picking the first of two
    plausible leave types on the user's behalf is how somebody's unpaid leave
    gets booked as annual.
    """
    if not wanted:
        return None
    needle = str(wanted).strip().lower()
    exact = [c for c in choices if c['label'].lower() == needle]
    if exact:
        return exact[0]
    partial = [c for c in choices if needle in c['label'].lower()]
    return partial[0] if len(partial) == 1 else None


def apply_for_leave_preview(arguments, context):
    """Work out exactly what this request would be, and ask."""
    start, problem = resolve_date(arguments.get('start_date'))
    if problem:
        return invalid(problem)
    if not start:
        return invalid(
            "No start date was given. Ask the user which day the leave starts, "
            "then call this again with start_date as YYYY-MM-DD."
        )

    # A one-day leave is the common case and saying the date twice is the
    # commonest way a model gets it wrong, so an absent end date means the
    # same day rather than an error.
    end, problem = resolve_date(arguments.get('end_date'), default=start)
    if problem:
        return invalid(problem)

    if days_between(start, end) is None:
        return invalid(
            f"The leave would end ({end}) before it starts ({start}). Ask the "
            f"user for the correct dates."
        )

    choices, problem = _policy_choices(context)
    if problem:
        return unavailable(problem)

    # A policy id set by an earlier CHOICE card wins over a name the model
    # guessed: the user picked it from HRM's own list, which is as authoritative
    # as this gets.
    chosen = _by_id(choices, arguments.get('leave_policy_id'))
    if chosen is None:
        chosen = _match_policy(choices, arguments.get('leave_type'))
    if chosen is None:
        # Not an error: a question. The user is shown the real list and picks,
        # and the tool is called again with a name that matches exactly.
        return proposed(
            "You do not know which kind of leave this should be, and you do "
            "not know what the choices are. The user has been shown the real "
            "list on screen and will tap one. Ask which kind they want, in one "
            "short sentence. Do NOT list, name, guess or give examples of any "
            "leave type. Nothing has been submitted.",
            Interaction(
                kind=Kind.CHOICE,
                title='Which kind of leave?',
                summary=pretty_range(start, end),
                options=tuple(
                    Option(choice['id'], choice['label']) for choice in choices
                ),
                # Answering this asks the next question rather than applying
                # for anything: the chosen policy goes back through the preview,
                # which returns the card with the real day count and balance on
                # it. The user never confirms a leave request they have not
                # seen the consequences of.
                stage=Stage.PREVIEW,
                option_argument='leave_policy_id',
                arguments={'start_date': start, 'end_date': end,
                           'reason': reason_of(arguments)},
            ),
        )

    return _preview_card(context, chosen, start, end, reason_of(arguments))


def _preview_card(context, chosen, start, end, reason):
    """HRM's own preview, rendered as a card.

    The facts on it are HRM's arithmetic, not ours and certainly not the
    model's: the day count with the company's holidays applied, and the balance
    for every calendar year the leave touches. A request spanning December into
    January has to fit in both years independently, which is the kind of rule
    nobody remembers and everybody is caught by.
    """
    try:
        preview = get(f'{BASE}/leave-request-preview/', context, {
            'leave_policy_id': chosen['id'],
            'leave_start_date': start,
            'leave_end_date': end,
        }) or {}
    except Exception:
        logger_warn = 'Leave preview failed'
        from ._http import logger
        logger.warning(logger_warn, exc_info=True)
        return unavailable(
            "The details of this leave request could not be worked out, so it "
            "has not been set up. Tell the user to try again shortly."
        )

    body = preview.get('data') if isinstance(preview.get('data'), dict) else preview
    leave_days = body.get('leave_days')
    can_submit = body.get('can_submit')
    blocking = body.get('blocking_reason')
    overlapping = body.get('overlapping_request_id')

    if can_submit is False:
        # Refused before it is offered. Showing a Submit button on a request
        # HRM will reject is worse than not offering one: the user clicks,
        # waits, and gets the refusal anyway, having been led to expect
        # otherwise.
        note = blocking or 'This leave request cannot be submitted.'
        reference = (links.my_request(overlapping, 'The clashing request')
                     if overlapping else links.my_requests())
        return ok(
            f'This leave request cannot be submitted: {note} Nothing has been '
            f'created.',
            note='Tell the user exactly this reason.',
            data=body,
            references=links.references(reference),
        )

    facts = [Fact('Leave type', chosen['label'])]
    facts.append(Fact('Dates', pretty_range(start, end)))
    if leave_days is not None:
        facts.append(Fact('Working days used', f'{number(leave_days):g}', emphasis=True))
    if reason:
        facts.append(Fact('Reason', str(reason)[:200]))

    warnings = []
    for year in body.get('years') or []:
        if not isinstance(year, dict):
            continue
        label = year.get('year')
        usable = number(year.get('usable_leave_days'))
        used_here = number(year.get('days_in_year'))
        if usable is not None and used_here is not None:
            facts.append(Fact(
                f'Balance for {label}',
                f'{usable:g} usable, {used_here:g} of them used by this request',
            ))
        if year.get('fits') is False:
            shortfall = number(year.get('shortfall'))
            warnings.append(
                f'Not enough balance in {label}'
                + (f' — {shortfall:g} day(s) short' if shortfall else '')
            )
    if body.get('spans_multiple_years'):
        warnings.append(
            'This leave crosses a calendar year, and each year is checked '
            'against its own balance.'
        )

    card = Interaction(
        kind=Kind.CONFIRM,
        title='Submit this leave request?',
        summary=f"{chosen['label']} · {pretty_range(start, end)}",
        facts=tuple(facts),
        warnings=tuple(warnings),
        options=(Option('submit', 'Submit request', Variant.PRIMARY),),
        references=links.references(links.my_requests()),
        # What the handler will receive, set here rather than inherited. The
        # model's original arguments are deliberately not carried through: the
        # policy id was resolved from HRM's own list and the dates were
        # normalised, so these are the values the facts above were computed
        # from and therefore the values the user actually agreed to.
        arguments={
            'leave_policy_id': chosen['id'],
            'start_date': start,
            'end_date': end,
            'reason': reason or '',
        },
    )

    return proposed(
        "Nothing has been submitted. " + ON_SCREEN + " Do NOT say it is "
        "submitted or applied.",
        card,
        data=body,
    )


def apply_for_leave(arguments, context):
    """Create the request. Reached only from a confirmed card."""
    data = {
        'leave_policy': arguments.get('leave_policy_id'),
        'leave_start_date': arguments.get('start_date'),
        'leave_end_date': arguments.get('end_date'),
    }
    if arguments.get('reason'):
        data['leave_reason'] = arguments['reason']

    payload = post(f'{BASE}/create/', context, data) or {}
    body = payload.get('data') if isinstance(payload.get('data'), dict) else payload
    request_id = body.get('id')

    return ok(
        'Leave request submitted. It is now pending approval.',
        data=body,
        references=links.references(
            links.my_request(request_id, 'Track this request'),
            links.my_requests(),
        ),
    )


# ---------------------------------------------------------------------------
# Cancelling


#: What to say when HRM does not let the employee cancel their own request.
CANNOT_SELF_CANCEL = (
    'A leave request cannot be cancelled by the employee once it has been '
    'submitted. To have it cancelled, ask HR or the approver it is currently '
    'waiting with.'
)


def cancel_my_leave_preview(arguments, context):
    """Show the request that would be cancelled, and ask."""
    request_id = arguments.get('leave_request_id')
    if not request_id:
        return _choose_a_request_to_cancel(context)

    try:
        payload = get(f'{BASE}/{request_id}/detail/', context) or {}
    except Exception:
        return unavailable(
            "That leave request could not be read, so nothing has been "
            "cancelled. Tell the user to try again shortly."
        )

    body = payload.get('data') if isinstance(payload.get('data'), dict) else payload
    status = clean(body.get('status'))
    if body.get('can_cancel') is False:
        # HRM's own answer to "may this person cancel this request". It no
        # longer lets an employee cancel leave once it is submitted, and
        # offering a "Cancel it" button that HRM then refuses is what showed
        # people "That could not be completed (400)". Read from the flag rather
        # than hardcoded, so the card comes back by itself if that rule changes.
        return ok(
            CANNOT_SELF_CANCEL + ' Nothing has been changed.',
            note='Tell the user exactly this. Do not offer to cancel it and do '
                 'not suggest trying again.',
            data=body,
            references=links.references(links.my_request(request_id)),
        )
    if status.lower() != 'pending':
        # HRM refuses this too, but saying so here means the user is told why
        # rather than shown a button that fails.
        return ok(
            f'That leave request is {status}, and only a pending request can be '
            f'cancelled here. Nothing has been changed.',
            note='Tell the user this, and that they should speak to their '
                 'approver.',
            data=body,
            references=links.references(links.my_request(request_id)),
        )

    label = name(body, 'leave_policy', 'leave_type_name', 'leave_type', fallback='Leave')
    card = Interaction(
        kind=Kind.CONFIRM,
        title='Cancel this leave request?',
        summary=f"{label} · "
                f"{pretty_range(body.get('leave_start_date'), body.get('leave_end_date'))}",
        facts=(
            Fact('Leave type', label),
            Fact('Days', clean(body.get('leave_days'))),
            Fact('Status', status),
        ),
        warnings=('Cancelling cannot be undone — you would need to apply again.',),
        options=(Option('cancel_request', 'Cancel it', Variant.DANGER),),
        references=links.references(links.my_request(request_id)),
        arguments={'leave_request_id': request_id},
    )

    return proposed(
        "Nothing has been cancelled yet. " + ON_SCREEN + " Do NOT say it is "
        "cancelled.",
        card,
        data=body,
    )


def _choose_a_request_to_cancel(context):
    """No id given: show the pending ones and let them pick."""
    try:
        payload = get(f'{BASE}/fetch/', context, {'status': 'Pending'})
    except Exception:
        return unavailable("The user's leave requests could not be read.")

    found = rows(payload, 'requests')
    if found is None:
        return unavailable("The user's leave requests could not be read.")
    if not found:
        return empty(
            'The user has no pending leave requests, so there is nothing to '
            'cancel.',
            references=(links.my_requests(),),
        )

    found = [row for row in found if row.get('can_cancel') is not False]
    if not found:
        return ok(
            CANNOT_SELF_CANCEL + ' Nothing has been changed.',
            note='Tell the user exactly this. Do not offer to cancel it and do '
                 'not suggest trying again.',
            references=(links.my_requests(),),
        )

    options = tuple(
        Option(
            str(row.get('id')),
            f"{name(row, *LEAVE_TYPE, fallback='Leave')} · "
            f"{pretty_range(row.get('leave_start_date'), row.get('leave_end_date'))}",
        )
        for row in found[:10] if row.get('id')
    )

    return proposed(
        "Nothing has been cancelled. The user is being shown their pending "
        "requests to choose from. Ask which one they mean.",
        Interaction(
            kind=Kind.CHOICE,
            title='Which request should be cancelled?',
            options=options,
            references=links.references(links.my_requests()),
            # Picking one shows its details for confirmation. Cancelling
            # straight off a list is how somebody cancels the wrong week.
            stage=Stage.PREVIEW,
            option_argument='leave_request_id',
        ),
    )


def cancel_my_leave(arguments, context):
    """Cancel it. Reached only from a confirmed card."""
    request_id = arguments.get('leave_request_id')
    patch(f'{BASE}/{request_id}/cancel/', context, {})
    return ok(
        'Leave request cancelled.',
        data={'leave_request_id': request_id},
        references=links.references(links.my_requests(), links.my_balance()),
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
    requires=((FEATURE, 'view'),),
    scope=Scope.SELF,
    triggers=('leave', 'balance', 'days', 'remaining', 'entitlement', 'holiday',
              'vacation', 'annual', 'sick', 'casual', 'left'),
    phrases=('leave balance', 'days left', 'how many days', 'days remaining',
             'enough leave'),
))

register_tool(ToolSpec(
    name='my_leave_requests',
    description=(
        "List the user's own leave requests and their approval status. Use this "
        "when they ask what leave they have applied for, whether a request was "
        "approved, or about their leave history. Only leave THEY applied "
        "for: it knows nothing about requests they approved or rejected for "
        "other people, and there is no tool for that history -- say so."
    ),
    summary='List your leave requests and their status',
    parameters={
        'type': 'object',
        'properties': {
            'status': {
                'type': 'string',
                'enum': ['pending', 'approved', 'rejected', 'cancelled'],
                'description': 'Only requests with this status.',
            },
            'start_date': {
                'type': 'string',
                'description': 'Only leave starting on or after this date, YYYY-MM-DD.',
            },
            'end_date': {
                'type': 'string',
                'description': 'Only leave starting on or before this date, YYYY-MM-DD.',
            },
        },
        'required': [],
    },
    handler=my_leave_requests,
    requires=((FEATURE, 'view'),),
    scope=Scope.SELF,
    triggers=('leave', 'request', 'requests', 'applied', 'application',
              'approved', 'rejected', 'pending', 'status', 'history'),
    phrases=('my leave', 'my requests', 'my application', 'was it approved',
             'leave status', 'applied for'),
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
    requires=((FEATURE, 'view'),),
    scope=Scope.REFERENCE,
    triggers=('leave', 'types', 'type', 'kinds', 'policy', 'entitled',
              'eligible', 'allowed'),
    phrases=('kinds of leave', 'leave types', 'what leave can'),
))

register_tool(ToolSpec(
    name='apply_for_leave',
    description=(
        "Start a leave request for the user. Use this when they want to apply "
        "for, book, take or request leave for themselves.\n\n"
        "This does NOT submit anything on its own. It works out the details and "
        "shows the user a card to confirm. Tell them what it would be and ask "
        "them to confirm; never say the leave has been applied for."
    ),
    summary='Apply for leave (you confirm before anything is submitted)',
    parameters={
        'type': 'object',
        'properties': {
            'start_date': {
                'type': 'string',
                'description': 'First day of leave, as YYYY-MM-DD.',
            },
            'end_date': {
                'type': 'string',
                'description': (
                    'Last day of leave, as YYYY-MM-DD. Leave it out for a '
                    'single day.'
                ),
            },
            'leave_type': {
                'type': 'string',
                'description': (
                    'The kind of leave, e.g. "casual" or "sick". Leave it out '
                    'if the user has not said, and they will be asked.'
                ),
            },
            'reason': {
                'type': 'string',
                'description': 'The reason, if the user gave one.',
            },
        },
        'required': ['start_date'],
    },
    handler=apply_for_leave,
    preview=apply_for_leave_preview,
    requires=((FEATURE, 'create'),),
    scope=Scope.SELF,
    mutating=True,
    confirm=Confirm.ALWAYS,
    triggers=('apply', 'leave', 'book', 'take', 'request', 'off', 'holiday',
              'vacation', 'sick', 'casual'),
    phrases=('apply for leave', 'take leave', 'book leave', 'request leave',
             'day off', 'days off', 'time off', 'apply leave'),
))

register_tool(ToolSpec(
    name='cancel_my_leave',
    description=(
        "Cancel one of the user's own pending leave requests. Use this when "
        "they want to withdraw, cancel or call off leave they applied for.\n\n"
        "This does NOT cancel anything on its own. It checks whether the "
        "request can still be cancelled by them and either says why not, or "
        "shows the request and asks them to confirm."
    ),
    summary='Cancel one of your leave requests (you confirm first)',
    parameters={
        'type': 'object',
        'properties': {
            'leave_request_id': {
                'type': 'integer',
                'description': (
                    'Which request, by the id shown in their leave list. Leave '
                    'it out if the user has not said which, and they will be '
                    'asked to pick.'
                ),
            },
        },
        'required': [],
    },
    handler=cancel_my_leave,
    preview=cancel_my_leave_preview,
    requires=((FEATURE, 'cancel'),),
    scope=Scope.SELF,
    mutating=True,
    confirm=Confirm.ALWAYS,
    triggers=('cancel', 'withdraw', 'leave', 'request', 'undo', 'revoke'),
    phrases=('cancel my leave', 'withdraw my leave', 'cancel the request',
             'call off'),
))
