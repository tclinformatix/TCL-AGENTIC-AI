"""Attendance for other people, at sites -- the location-scoped case.

Kept apart from leave because it is the tool that most needs the scoping rule to
be right: HRM's analytics endpoint returns the **whole company** when no
``location_id`` is passed, because the frontend always passes one. The executor
fills that in from the caller's access snapshot, which is what stops a tool that
looks like a site report from being a way to read every site.
"""
import logging
from datetime import datetime
from zoneinfo import ZoneInfo

from ..registry import Scope, ToolSpec, register_tool
from ..results import empty, layout, ok, unavailable
from ._http import get


logger = logging.getLogger('nexora_ai.agent')

# HRM dates attendance in the company timezone, not the AI server's.
COMPANY_TZ = ZoneInfo('Asia/Dhaka')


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

    day = arguments.get('date') or datetime.now(COMPANY_TZ).date().isoformat()
    location_ids = list(context.location_ids or [])
    if not location_ids:
        return empty("The user's account is not assigned to any location.")

    access = context.access
    # Narrowing by name only ever picks among the locations the user may already see.
    wanted = (arguments.get('location') or '').strip().lower()
    if wanted:
        matched = [lid for lid in location_ids
                   if wanted in (access.location_name(lid) or '').lower()]
        if not matched:
            return empty(f"No location matching '{arguments.get('location')}' is available to this user.")
        location_ids = matched
    totals = {'present': 0, 'absent': 0, 'late': 0, 'on_leave': 0, 'expected': 0,
              'attended': 0, 'scheduled': 0}
    per_location, failures, table = [], [], []

    for location_id in location_ids:
        try:
            payload = get(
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
        # HRM's own definition: attended / scheduled, with leave and holidays excluded.
        scheduled = int(headcount.get('scheduled') or 0)
        totals['scheduled'] += scheduled
        totals['attended'] += int(headcount.get('attended') or 0)

        table.append((access.location_name(location_id), present, absent, late,
                      on_leave, expected))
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
    rate = (f"{totals['attended'] / totals['scheduled'] * 100:.0f}% attendance rate"
            if totals['scheduled'] else 'attendance rate not available')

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
        # One site is a sentence; several are a table.
        display=layout(
            title=f'Attendance on {day}',
            facts=[('Present', totals['present']), ('Expected', totals['expected']),
                   ('Absent', totals['absent']), ('Late', totals['late']),
                   ('On leave', totals['on_leave'])],
            columns=('Location', 'Present', 'Absent', 'Late', 'On leave', 'Expected'),
            align=('', 'right', 'right', 'right', 'right', 'right'),
            rows=table,
            notes=[f"No data for {', '.join(failures)}."] if failures else (),
        ) if len(table) > 1 else None,
    )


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
    # No bare 'who' -- it is in every question about a person, including every
    # leave question -- and no 'in', which is a stop word and never reaches
    # scoring anyway.
    triggers=('attendance', 'present', 'absent', 'late', 'office',
              'today', 'headcount', 'turnout', 'site', 'location'),
))
