"""Talking to HRM, the same way every time.

Shared by every handler in the catalogue. Small, and each piece is here because
getting it wrong produced a specific, confident, wrong answer rather than an
error -- which is the failure mode worth spending code on.
"""
import logging
import re
from datetime import date, timedelta

from service_gateway.hrm import hrm

logger = logging.getLogger('nexora_ai.agent')

#: Someone is waiting on a cursor. One attempt, a tight ceiling: a tool that
#: takes twenty seconds to fail has already ruined the reply it was meant to
#: improve, and the gateway's default of two retries would treble that.
TIMEOUT = 12
RETRIES = 0

#: A write gets longer, because the far side is doing real work -- HRM's leave
#: approval walks a signatory chain, rewrites attendance rows and sends
#: notifications inside one transaction. It still does not retry: a POST that
#: timed out may have been applied, and the second attempt would approve the
#: same leave twice.
WRITE_TIMEOUT = 25


def get(path, context, params=None):
    """A GET to HRM as the caller. Raises for the executor to interpret."""
    return hrm.get(
        path,
        params=params or {},
        user_token=context.user_token,
        timeout=TIMEOUT,
        retries=RETRIES,
    )


def post(path, context, data=None, params=None):
    """A POST to HRM as the caller.

    Only ever reached from :mod:`agent.tools.confirmed` -- that is, from a click
    -- because every write in this catalogue declares ``Confirm.ALWAYS``.
    """
    return hrm.post(
        path,
        data=data or {},
        params=params or {},
        user_token=context.user_token,
        timeout=WRITE_TIMEOUT,
        retries=RETRIES,
    )


def patch(path, context, data=None, params=None):
    """A PATCH to HRM as the caller. HRM's v2 cancel and update use it."""
    return hrm.patch(
        path,
        data=data or {},
        params=params or {},
        user_token=context.user_token,
        timeout=WRITE_TIMEOUT,
        retries=RETRIES,
    )


def rows(payload, *keys):
    """The list inside an HRM response, whichever key it used.

    HRM's endpoints return sometimes a bare list, sometimes ``{'data': [...]}``,
    sometimes ``{'results': [...]}``. Guessing wrong yields an empty list,
    which this service would then report as "you have no leave" -- a confident,
    specific, wrong answer. So the keys are tried explicitly and an unreadable
    shape is a failure, not an emptiness.

    The v2 endpoints paginate, which nests the rows one level further down
    under ``data.results``. Unwrapped here rather than in each handler, because
    a handler that forgets produces exactly the same confident emptiness.
    """
    if isinstance(payload, list):
        return payload
    if not isinstance(payload, dict):
        return None

    for key in keys + ('data', 'results', 'balances', 'requests'):
        value = payload.get(key)
        if isinstance(value, list):
            return value
        if isinstance(value, dict):
            # `get('results') or get('data')` would be wrong here, and wrong in
            # the direction that matters: an empty page is a *list*, and `or`
            # treats it as absent and falls through to "unreadable". A person
            # with nothing pending would be told the request failed.
            nested = value.get('results')
            if nested is None:
                nested = value.get('data')
            if isinstance(nested, list):
                return nested
    return None


def total_count(payload, fallback):
    """How many rows there are in total, not just on this page.

    "4 leave requests" when the page held 4 of 60 is a wrong answer that reads
    as a right one, and it is the specific thing paginating a list does to an
    assistant that counts what it was handed.
    """
    if isinstance(payload, dict):
        for key in ('count', 'total', 'total_count'):
            value = payload.get(key)
            if isinstance(value, int):
                return value
        nested = payload.get('data')
        if isinstance(nested, dict):
            return total_count(nested, fallback)
    return fallback


def number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def clean(value, fallback='—'):
    text = str(value).strip() if value is not None else ''
    return text or fallback


def name(row, *keys, fallback='—'):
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
            value = (value.get('name') or value.get('title')
                     or value.get('leave_type') or value.get('employee_full_name'))
        if value:
            return clean(value, fallback)
    return fallback


#: Every spelling HRM uses for the same idea, across the endpoints these tools
#: call, most specific first. These exist as named constants rather than as
#: argument lists written out at each call site because the alternative was
#: tried and failed: eight handlers each guessed their own keys, the fixtures
#: were written from the same guesses, and the suite proved the guesses
#: consistent with themselves while the balance tool labelled every row
#: "Leave". A wrong key is not an error here -- ``name`` simply falls through
#: to its fallback -- so nothing anywhere will tell you. The spellings below
#: are read off HRM's serialisers; the source for each is named so they can be
#: checked again when HRM changes.
#:
#: ``employee_leave.py::get_employee_leave_balances`` -> ``policy_name``
#: ``employee_leave_serializer.py`` (list/detail)     -> ``leave_policy.leave_type``
#: ``leave_management_serializer.py``                 -> ``leave_policy.leave_type``
#: ``serializers.py::get_leave_request_details``      -> ``leave_type``
#: ``workforce.py::_leave_row``                       -> ``leave_type``
LEAVE_TYPE = ('leave_type_name', 'leave_policy', 'leave_type', 'policy_name')

#: ``serializers.py::get_leave_request_details`` -> ``employee_name``;
#: the v2 list serialisers nest ``employee.employee_full_name``;
#: ``workforce.py::_leave_row`` -> ``name``.
PERSON = ('employee_name', 'employee_full_name', 'employee', 'full_name', 'name')

#: ``LeaveRequest`` fields, the approvals detail block, and the dashboard row,
#: which spell the same three things three ways.
START = ('leave_start_date', 'start_date', 'from')
END = ('leave_end_date', 'end_date', 'to')
DAYS = ('leave_days', 'days', 'total_days', 'number_of_days')

#: When somebody is back at work. ``returns_on`` is the only one that is
#: already the day *after* the leave ends; the rest are the last day off, which
#: is why it is tried first rather than being treated as a synonym.
RETURNS = ('returns_on', 'return_date') + END

#: The key HRM's eligible-leave-policy endpoints put their list under.
#:
#: Both of them -- ``employee-leave-request/utils/?leave=true`` and
#: ``leave-management/eligible-leave-policies/`` -- build their response with
#: ``MetadataBuilder.add_employee_eligible_leave_policies(key="leave", ...)``,
#: which produces ``{"leave": {"count": n, "next": ..., "results": [...]}}``.
#:
#: ``leave`` first, and the rest kept only as tolerance. Missing this key is
#: what made the assistant tell people they had no leave types and send them to
#: their HR administrator, while the balance tool was listing three of them one
#: message earlier.
POLICY_LIST = ('leave', 'leave_policies', 'leave_types', 'types')

#: Keys under which HRM wraps a leave request's own fields inside another row.
#: The approvals queue is the one that matters: it serialises
#: ``LeaveRequestApproval`` with ``fields = '__all__'`` and hangs everything a
#: person would recognise -- who, which leave, which dates -- off
#: ``leave_request_details``.
_NESTED = ('leave_request_details', 'details')


def value(row, *keys, default=None):
    """The first of ``keys`` this row actually has."""
    if not isinstance(row, dict):
        return default
    for key in keys:
        found = row.get(key)
        if found not in (None, ''):
            return found
    return default


def merged(row):
    """One flat row out of HRM's wrapper-plus-detail shape.

    **The top level wins on every key**, which is the entire reason this is a
    function and not a ``dict.update``. On an approvals row ``id`` is the
    ``LeaveRequestApproval`` id, while ``leave_request_details['id']`` is the
    ``LeaveRequest`` id -- and those two go to *different endpoints*
    (``{pk}/approve/`` wants the first, ``bulk-action/`` the second). Letting
    the nested block win would leave every id looking present and correct while
    pointing at the wrong object, which is the one failure in this module that
    would act on the wrong record rather than merely fail to read one.
    """
    if not isinstance(row, dict):
        return row
    for key in _NESTED:
        nested = row.get(key)
        if isinstance(nested, dict):
            return {**nested, **row}
    return row


def this_year():
    return date.today().year


_ISO = re.compile(r'^\d{4}-\d{2}-\d{2}$')

#: Words people use for a date, and a small model writes into a date field
#: instead of resolving them. Handled here rather than explained to the model:
#: a lookup table is free and correct, and a sentence in a prompt asking a 3B
#: model to convert "tomorrow" into a date is neither.
_RELATIVE = {
    'today': 0, 'now': 0,
    'tomorrow': 1, 'tmrw': 1,
    'yesterday': -1,
}


def resolve_date(value, default=None):
    """A date from whatever the model put in the field.

    Returns ``(iso_string, problem)``. A problem is a sentence for the model,
    never an exception: "next Tuesday" is a perfectly reasonable thing for a
    person to say and the right response is to ask which date they mean, not to
    fail the turn.

    Deliberately narrow. It resolves what is unambiguous and refuses everything
    else, because a date guessed wrong in a leave application is a day of
    somebody's holiday booked on the wrong date -- and the failure is silent,
    since the confirmation card will show the date it resolved to and a person
    skim-reading confirms it.
    """
    if value is None or str(value).strip() == '':
        return (default.isoformat() if hasattr(default, 'isoformat') else default), None

    text = str(value).strip().lower()

    if _ISO.match(text):
        return text, None

    if text in _RELATIVE:
        return (date.today() + timedelta(days=_RELATIVE[text])).isoformat(), None

    return None, (
        f"{value!r} is not a date this can use. Ask the user for the exact "
        f"date, and pass it as YYYY-MM-DD."
    )


def days_between(start, end):
    """Inclusive calendar days, or ``None`` if either date is unreadable.

    Calendar days, **not** leave days: HRM decides how many of these count
    against a balance, because only HRM knows the company's holidays, its
    non-working days and whether the policy includes them. This is for saying
    "5 to 7 October" out loud, never for a number the user might act on.
    """
    try:
        first = date.fromisoformat(str(start))
        last = date.fromisoformat(str(end))
    except (TypeError, ValueError):
        return None
    return (last - first).days + 1 if last >= first else None


def pretty_range(start, end):
    """"5 October" or "5 to 7 October 2026", for a card's summary line."""
    try:
        first = date.fromisoformat(str(start))
        last = date.fromisoformat(str(end))
    except (TypeError, ValueError):
        return f'{clean(start)} to {clean(end)}'

    if first == last:
        return first.strftime('%-d %B %Y')
    if (first.year, first.month) == (last.year, last.month):
        return f"{first.strftime('%-d')} to {last.strftime('%-d %B %Y')}"
    if first.year == last.year:
        return f"{first.strftime('%-d %B')} to {last.strftime('%-d %B %Y')}"
    return f"{first.strftime('%-d %B %Y')} to {last.strftime('%-d %B %Y')}"
