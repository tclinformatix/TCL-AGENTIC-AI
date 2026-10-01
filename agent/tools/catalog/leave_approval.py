"""Deciding other people's leave.

An approver's queue, and the two verbs that empty it. This is the highest-stakes
corner of the catalogue: an approval changes someone else's pay and someone
else's plans, and it cascades -- HRM's approval save walks the signatory chain,
auto-settles sibling rows at the same layer, rewrites attendance records for the
dates, deducts the balance and emails the employee, all inside one transaction.
There is no partial version of it and no undo short of an override by the
highest layer.

### The two id spaces, which is the thing to get right here

HRM uses two different ids for what a user thinks of as one object, on adjacent
routes of the same viewset:

* ``leave-management/{pk}/approve/`` and ``/reject/`` take a
  **LeaveRequestApproval** id -- one row per approver per request.
* ``leave-management/bulk-action/`` takes **LeaveRequest** ids.
* ``leave-management/{pk}/detail/`` takes a **LeaveRequest** id.

Passing one where the other belongs does not error in any obvious way: the ids
are small integers from overlapping ranges, so it finds *a* row, belonging to
someone else. The defence is that **the model never supplies either**. Both come
from the queue listing this module fetched itself, carried into the card's
stored arguments, and the user picks by name and date. A model that hallucinates
a number has nothing to hallucinate it into.

### Rejecting needs a reason

HRM 400s a rejection with no comment, and so does a bulk rejection. That is not
a validation quirk to route around -- an approver who rejects leave owes the
person an explanation. So rejecting is an ``INPUT`` card, never a yes/no.
"""
from difflib import SequenceMatcher

from agent import links
from agent.interactions import (
    ON_SCREEN,
    ROLE_PICK,
    Fact,
    Field,
    Interaction,
    Kind,
    Option,
    Stage,
    Variant,
)

from ..registry import Confirm, Scope, ToolSpec, register_tool
from ..results import empty, invalid, layout, ok, proposed, unavailable
from ._http import (DAYS, END, LEAVE_TYPE, PERSON, START, clean, get,
                    merged, name, post, pretty_range, resolve_date, rows,
                    value)

QUEUE = '/api/service_leave_management/approvals/pending-approvals/'
MANAGE = '/api/service_leave_management/leave-management'

#: Reading the queue rides on the legacy approvals feature, which is the only
#: endpoint that returns an ``approval_id`` alongside ``can_override`` and
#: ``approver_type``. Acting rides on the v2 feature. They are genuinely
#: different grants in HRM and are not interchangeable.
READ_FEATURE = 'leave-approval'
ACT_FEATURE = 'employee-leave-management'


def _stage(row):
    """Where a queue row sits in the approval chain, lowest first.

    Mirrors HRM's own ``_approval_stage_index``: line manager, then department
    head, then the signatory layers in order. It is duplicated here rather than
    asked for because HRM does not send the index, and the ordering is what
    decides which of a person's rows is the one they can actually act on.
    """
    if row.get('line_manager'):
        return 0
    if row.get('department_lead'):
        return 1
    try:
        return 2 + int(row.get('signatory_layer_number'))
    except (TypeError, ValueError):
        return 2


def _actionable(row):
    """Whether it is this approver's turn on this request, right now.

    HRM's queue answers "are you named on this?"; ``can_act_now`` answers "may
    you decide it?", and the two differ constantly. A department head is named
    the moment a request is created but cannot act until the line manager has
    gone first, and `approve_leave` refuses those with a 400 -- so a card built
    over one is a button that cannot work, offered to somebody who has every
    reason to believe it will.

    Missing means an HRM that predates the field, and there the old behaviour
    is the safer default: showing a row that might not act beats hiding a whole
    queue because one key is absent.
    """
    return row.get('can_act_now', True) is not False


#: How close a misspelling may be and still count.
#:
#: Measured rather than guessed, and the margin is narrower than it looks.
#: "lasker"/"laskar" scores 0.833 and must pass; "islam"/"aslam" scores 0.800
#: and must not. That leaves almost nowhere to stand, and 0.82 does admit one
#: uncomfortable pair -- "farhan"/"farhad", 0.833, two different people.
#:
#: Which is survivable only because of what sits either side of it. The strict
#: pass runs first, so a real match is never displaced by a near one; both
#: names would have to be in the same approval queue for the ambiguity to
#: arise at all; and the result is a confirmation card naming the person,
#: their leave type and their dates, which changes nothing until it is
#: clicked. The cost of a wrong guess here is a card the user declines.
_CLOSE_ENOUGH = 0.82

#: Below this, near-misses are not typos -- they are different short names.
#: "ali" and "abi" are two people, and a card that confuses them is a card that
#: approves the wrong person's leave.
_MIN_FUZZY_LENGTH = 4


def _words(row):
    """The name and employee id of a queue row, as lowercase words."""
    text = (
        name(row, *PERSON, fallback='') + ' ' + clean(row.get('employee_id'), '')
    )
    return [word for word in text.lower().replace('.', ' ').split() if word]


def _token_matches(token, words):
    """One word of what the user typed, against one row's words."""
    if any(token in word for word in words):
        return True
    if len(token) < _MIN_FUZZY_LENGTH:
        return False
    return any(
        SequenceMatcher(None, token, word).ratio() >= _CLOSE_ENOUGH
        for word in words
    )


def _matching(found, wanted):
    """Rows about the person the user named -- and only those.

    Every word of what they said has to land somewhere in the name or the
    employee id, so "tanvir ahmed" needs both. Matching on words rather than on
    the whole string is what lets "safuan saifee" find "Safuan Alam Saifee",
    which a plain substring test cannot.

    **Exact first, then close.** People type names they have heard rather than
    read -- "Mahit Lasker" for "Md. A Mahit Laskar" -- and a system that
    answers a one-letter slip with "nobody by that name" is one people stop
    using. But a near-miss must never beat a real match, so the fuzzy pass only
    runs when the strict pass found nothing; otherwise the approver who
    genuinely is in the queue could be edged out by somebody whose name merely
    looks similar.

    The safety net under all of it is that this chooses what to *show*, never
    what to do. One match still renders a confirmation card naming the person,
    their leave type and their dates, and nothing happens until it is clicked.
    """
    tokens = [token for token in wanted.replace('.', ' ').split() if token]
    if not tokens:
        return list(found)

    rows_with_words = [(row, _words(row)) for row in found]

    exact = [
        row for row, words in rows_with_words
        if all(any(token in word for word in words) for token in tokens)
    ]
    if exact:
        return exact

    return [
        row for row, words in rows_with_words
        if all(_token_matches(token, words) for token in tokens)
    ]


def _one_per_request(found):
    """One row per leave request -- the earliest stage the caller holds.

    The queue is a list of **approval rows**, not of requests, and one person
    can hold several rows on the same request: HRM creates a line-manager row
    and a department-head row whenever the policy sets both flags, and in a
    small company the same person is often both. Left alone that reaches the
    user as a card asking which of two identical lines they meant -- an
    unanswerable question, because the two lines describe the same three days
    of the same person's leave.

    It is not only cosmetic. The rows are not interchangeable:

    * ``{pk}/approve/`` on the department-head row 400s with "you cannot
      approve this request at this time" while the line-manager row beneath it
      is still pending, so half of the duplicate options were dead buttons.
    * ``bulk-action/`` is keyed by LeaveRequest id, so a duplicate put the same
      id into the list twice.

    Keeping the lowest stage picks the row HRM will accept, and HRM's own
    ``_cascade_consecutive_self_approvals`` then settles the caller's higher
    rows on the same request inside the same transaction. One click, one
    approval, which is what was being asked for.
    """
    best, order = {}, []
    for row in found:
        approval_id, request_id = _ids(row)
        # An unreadable request id must not collapse unrelated rows into one,
        # so those stay keyed by their own approval id and survive untouched.
        key = f'request:{request_id}' if request_id else f'approval:{approval_id}'
        if key not in best:
            best[key] = row
            order.append(key)
        else:
            # Actionable first, then earliest stage. A request where the caller
            # holds both a row they may act on and one they may not should
            # reach them as the row that works.
            current = best[key]
            better = (
                (_actionable(row), -_stage(row))
                > (_actionable(current), -_stage(current))
            )
            if better:
                best[key] = row
    return [best[key] for key in order]


def _queue(context):
    """The caller's pending approvals, flattened and one per request.

    The rows are ``merged`` on the way out, once, rather than at each of the
    eight places that read one. HRM serialises this queue as a
    ``LeaveRequestApproval`` with ``fields = '__all__'`` and hangs everything a
    person would recognise off ``leave_request_details``, so an unflattened row
    has an id, a status and almost nothing else worth showing: every card and
    every line below would render "An employee · leave" over a blank date
    range, and none of it would fail loudly enough to notice.
    """
    payload = get(QUEUE, context)
    found = rows(payload, 'approvals', 'pending')
    if found is None:
        return None
    return _one_per_request(
        merged(row) for row in found if isinstance(row, dict)
    )


def _describe(row):
    """One queue row, as a line a person would recognise."""
    return (
        f"{name(row, *PERSON, fallback='An employee')}"
        f" · {name(row, *LEAVE_TYPE, fallback='leave')}"
        f" · {pretty_range(value(row, *START), value(row, *END))}"
        f" · {clean(value(row, *DAYS))} day(s)"
    )


def _queue_table(title, found):
    """Leave requests as rows, for a list long enough to need columns."""
    if len(found) < 2:
        return None
    return layout(
        title=title,
        facts=[('Requests', len(found))],
        columns=('Employee', 'Leave type', 'Dates', 'Days'),
        align=('', '', '', 'right'),
        rows=[
            (name(row, *PERSON, fallback='An employee'),
             name(row, *LEAVE_TYPE, fallback='Leave'),
             pretty_range(value(row, *START), value(row, *END)),
             clean(value(row, *DAYS)))
            for row in found
        ],
    )


def _ids(row):
    """``(approval_id, leave_request_id)`` from a queue row.

    Both are read, and named apart, because the endpoints below want different
    ones. HRM's queue serialiser has used several spellings for the request id
    across versions, so they are tried explicitly rather than assumed -- a
    missing id here would otherwise become a card that approves nothing, or
    worse, the wrong thing.
    """
    approval_id = row.get('id') or row.get('approval_id')

    request_id = row.get('leave_request_id')
    if not request_id:
        nested = row.get('leave_request')
        request_id = nested.get('id') if isinstance(nested, dict) else nested
    if not request_id:
        # ``merged`` keeps the top level's ``id`` -- the approval's -- so the
        # request's own id has to be read from the block it came in.
        detail = row.get('leave_request_details')
        request_id = detail.get('id') if isinstance(detail, dict) else None

    return approval_id, request_id


# ---------------------------------------------------------------------------
# Reading the queue


def pending_leave_approvals(arguments, context):
    """Leave requests waiting on the caller to approve.

    Split into the ones they may decide now and the ones that are theirs but
    not yet theirs to act on. Both belong in an answer to "what is waiting for
    me" -- work coming your way is worth knowing about -- but they must not be
    counted together, because the number people read off this line is the
    number of decisions they think they are about to make.
    """
    found = _queue(context)
    if found is None:
        return unavailable(
            "HRM returned an approvals list this assistant could not read."
        )
    if not found:
        return empty(
            'Nothing is waiting for the user to approve.',
            references=(links.approval_queue(),),
        )

    mine = [row for row in found if _actionable(row)]
    later = [row for row in found if not _actionable(row)]

    if not mine:
        return empty(
            f'Nothing is the user\'s to decide yet. {len(later)} request(s) '
            'name them as an approver but are waiting on an earlier approver '
            'first:\n'
            + '\n'.join(f'- {_describe(row)}' for row in later[:10]),
            note='Do NOT offer to approve or reject any of them.',
            references=(links.approval_queue(),),
        )

    lines = [f'- {_describe(row)}' for row in mine[:15]]
    more = f'\n(and {len(mine) - 15} more)' if len(mine) > 15 else ''

    chips = []
    if len(mine) <= 3:
        chips = [
            links.leave_request(
                _ids(row)[1],
                label=name(row, *PERSON, fallback='Request'),
            )
            for row in mine
        ]

    text = (
        f'{len(mine)} leave request(s) waiting for the user to approve:\n'
        + '\n'.join(lines) + more
    )
    if later:
        text += (
            f'\n\nA further {len(later)} name(s) them as an approver but are '
            'waiting on an earlier approver first, so they cannot act on them '
            'yet:\n'
            + '\n'.join(f'- {_describe(row)}' for row in later[:5])
        )

    return ok(
        text,
        note=('Mention the ones waiting on an earlier approver only if it is '
              'useful.') if later else '',
        data=mine,
        references=links.references(*chips, links.approval_queue()),
        display=_queue_table('Waiting for your approval', mine),
    )


# ---------------------------------------------------------------------------
# Deciding one


def _pick_one(context, arguments, verb, stage_argument='approval_id'):
    """``(row, card_or_none, problem_or_none)``.

    Narrowing the queue to the one request the user means. The employee's name
    is how a person refers to these -- "approve Rahim's leave" -- so that is
    what is matched, and an *absent* name produces a list to pick from rather
    than a guess. Approving the wrong person's leave is not a recoverable
    mistake.

    A name that matches nothing is the opposite case and gets the opposite
    treatment: an answer, not a list. It used to fall back to the whole queue,
    which is how "approve Tanvir Ahmed's leave request" became a card offering
    three other people's.

    Being named on a row is also not the same as being able to decide it, so
    rows whose turn has not come round are dropped here rather than turned into
    a button HRM will refuse.
    """
    found = _queue(context)
    if found is None:
        return None, None, unavailable(
            'HRM returned an approvals list this assistant could not read.'
        )
    if not found:
        return None, None, empty(
            f'Nothing is waiting for the user to {verb}.',
            references=(links.approval_queue(),),
        )

    chosen_id = arguments.get(stage_argument)
    if chosen_id:
        row = next(
            (r for r in found if str(_ids(r)[0]) == str(chosen_id)), None
        )
        if row is None:
            return None, None, invalid(
                'That request is no longer in the approval queue — someone else '
                'may have acted on it. Tell the user, and offer to show the '
                'queue again.'
            )
        return row, None, None

    asked = (arguments.get('employee') or '').strip()
    if asked:
        matches = _matching(found, asked.lower())
        if not matches:
            # Never the rest of the queue. Falling back to `found` here is what
            # answered "I want to approve Tanvir Ahmed's leave request" with a
            # card offering three other people's leave -- the assistant looked
            # like it had found what was asked for, and the only thing standing
            # between that and approving a stranger's leave was the user
            # reading the names on a card they had every reason to trust.
            others = ', '.join(
                sorted({name(r, *PERSON, fallback='someone') for r in found})
            )
            return None, None, empty(
                f'Nothing from {asked} is waiting for the user to {verb}.',
                note=(f'The queue holds requests from: {others}. Say plainly '
                      f'that {asked} has nothing waiting. Do NOT offer any of '
                      'the others as if they were theirs.'),
                references=(links.approval_queue(),),
            )
        found = matches

    # A date the user gave picks the request, and is never traded for another.
    # "Reject Shanto's leave on 8 October" used to open a card for his leave of
    # 24-27 September -- the one request of his the queue held that this
    # approver could act on -- with nothing but the dates on the card to say
    # it was not the one that was asked for.
    if arguments.get('date'):
        day, date_problem = resolve_date(arguments.get('date'))
        if date_problem:
            return None, None, invalid(date_problem)
        on_that_day = [
            row for row in found
            if str(value(row, *START))[:10] <= day <= str(value(row, *END))[:10]
        ]
        if not on_that_day:
            theirs = '; '.join(_describe(row) for row in found[:6])
            return None, None, empty(
                f'No request covering {pretty_range(day, day)} is waiting for '
                f'the user to {verb}'
                + (f' from {asked}' if asked else '') + '.',
                note=(f'What is waiting: {theirs}. Say the request for that '
                      f'date is not in their queue, and name these only as '
                      f'what IS there. Do NOT open a card for a different date.'),
                references=(links.approval_queue(),),
            )
        found = on_that_day

    # Whose turn it is, not merely whose name is on it. A row the caller cannot
    # act on yet is a card whose button HRM answers with a 400.
    ready = [row for row in found if _actionable(row)]
    if not ready:
        waiting = ', '.join(
            sorted({name(r, *PERSON, fallback='someone') for r in found})
        )
        return None, None, empty(
            f'The user is named as an approver on {waiting}, but it is not '
            f'their turn yet — an earlier approver has to go first, so they '
            f'cannot {verb} it.',
            note='Tell them that, and do not offer a card.',
            references=(links.approval_queue(),),
        )
    found = ready

    if (asked or arguments.get('date')) and len(found) == 1:
        return found[0], None, None

    # Ask which one. Answering re-enters the preview with the approval id set,
    # so the user still sees the full details before deciding.
    card = Interaction(
        kind=Kind.CHOICE,
        title=f'Which request do you want to {verb}?',
        options=tuple(
            Option(str(_ids(row)[0]), _describe(row))
            for row in found[:10] if _ids(row)[0]
        ),
        references=links.references(links.approval_queue()),
        stage=Stage.PREVIEW,
        option_argument=stage_argument,
    )
    return None, card, None


def approve_leave_preview(arguments, context):
    row, card, problem = _pick_one(context, arguments, 'approve')
    if problem is not None:
        return problem
    if card is not None:
        return proposed(
            'Nothing has been approved. The user is being shown the queue to '
            'choose from. Ask which request they mean.',
            card,
        )

    approval_id, request_id = _ids(row)
    employee = name(row, *PERSON, fallback='This employee')

    warnings = []
    if row.get('can_override'):
        # The highest layer can settle a request the lower layers have not
        # finished with, and that is a different act from taking your turn.
        # Somebody clicking "approve" should know which one they are doing.
        warnings.append(
            'You are the final approver, so this decides the request outright.'
        )

    card = Interaction(
        kind=Kind.CONFIRM,
        title=f"Approve {employee}'s leave?",
        summary=_describe(row),
        facts=(
            Fact('Employee', employee),
            Fact('Leave type', name(row, *LEAVE_TYPE, fallback='Leave')),
            Fact('Dates', pretty_range(value(row, *START), value(row, *END))),
            Fact('Days', clean(value(row, *DAYS)), emphasis=True),
        ),
        warnings=tuple(warnings),
        fields=(
            Field('comments', 'Note (optional)', type='text',
                  placeholder='Anything the employee should see'),
        ),
        options=(Option('approve', 'Approve', Variant.PRIMARY),),
        references=links.references(links.leave_request(request_id)),
        arguments={'approval_id': approval_id},
    )

    return proposed(
        'Nothing has been approved yet. ' + ON_SCREEN + ' Do NOT say it is '
        'approved.',
        card,
        data=row,
    )


def approve_leave(arguments, context):
    """Approve it. Reached only from a confirmed card."""
    approval_id = arguments.get('approval_id')
    payload = post(f'{MANAGE}/{approval_id}/approve/', context, {
        'comments': arguments.get('comments') or 'Approved',
    }) or {}

    body = payload.get('data') if isinstance(payload.get('data'), dict) else payload
    employee = clean(body.get('employee_name'), 'The employee')
    status = clean(body.get('leave_status'), 'Approved')
    final = body.get('is_final_approval')

    sentence = f"Approved. {employee}'s leave request is now {status}."
    if final is False:
        # It moved a step, it is not finished. An approver told "approved" who
        # then sees it still pending in HRM stops trusting the assistant, and
        # they are right to.
        sentence += ' It still needs approval from the next signatory layer.'

    return ok(
        sentence,
        data=body,
        references=links.references(
            links.leave_request(body.get('leave_request_id')),
            links.approval_queue(),
        ),
    )


def reject_leave_preview(arguments, context):
    row, card, problem = _pick_one(context, arguments, 'reject')
    if problem is not None:
        return problem
    if card is not None:
        return proposed(
            'Nothing has been rejected. The user is being shown the queue to '
            'choose from. Ask which request they mean.',
            card,
        )

    approval_id, request_id = _ids(row)
    employee = name(row, *PERSON, fallback='This employee')

    card = Interaction(
        kind=Kind.INPUT,
        title=f"Reject {employee}'s leave?",
        summary=_describe(row),
        facts=(
            Fact('Employee', employee),
            Fact('Dates', pretty_range(value(row, *START), value(row, *END))),
        ),
        warnings=('The employee will be told, and will see your reason.',),
        # Required because HRM requires it, and because it should be: an
        # approver who rejects leave owes the person an explanation.
        fields=(
            Field('comments', 'Reason for rejecting', type='textarea',
                  required=True,
                  # What they already said, so it is not asked for twice.
                  value=(str(arguments.get('reason') or '').strip() or None),
                  placeholder='Why this is being rejected'),
        ),
        options=(Option('reject', 'Reject request', Variant.DANGER),),
        references=links.references(links.leave_request(request_id)),
        arguments={'approval_id': approval_id},
    )

    return proposed(
        'Nothing has been rejected yet. The user is being asked for a reason, '
        'which is required. Ask them to give one and confirm. Do NOT say it is '
        'rejected.',
        card,
        data=row,
    )


def reject_leave(arguments, context):
    """Reject it. Reached only from a confirmed card."""
    approval_id = arguments.get('approval_id')
    comments = (arguments.get('comments') or '').strip()
    if not comments:
        # Belt and braces: the field is required on the card, so this is only
        # reachable if a card were built without it. Better a clear refusal
        # than HRM's 400.
        return invalid(
            'A reason is required to reject leave, and none was given. Nothing '
            'has been changed.'
        )

    payload = post(f'{MANAGE}/{approval_id}/reject/', context,
                   {'comments': comments}) or {}
    body = payload.get('data') if isinstance(payload.get('data'), dict) else payload
    employee = clean(body.get('employee_name'), 'The employee')

    return ok(
        f"Rejected. {employee} has been told, with the reason given.",
        data=body,
        references=links.references(
            links.leave_request(body.get('leave_request_id')),
            links.approval_queue(),
        ),
    )


# ---------------------------------------------------------------------------
# Deciding several


def bulk_leave_decision_preview(arguments, context):
    """Offer the queue as a checkbox list.

    Nothing is preselected, and that is deliberate. "Approve all my pending
    leave" is a thing people say and mean loosely; a card that arrives with
    every box already ticked converts a loose sentence into fourteen approvals
    on one click. The user ticks what they meant.
    """
    action = (arguments.get('action') or 'approve').lower()
    if action not in ('approve', 'reject'):
        return invalid("The action must be either 'approve' or 'reject'.")

    found = _queue(context)
    if found is None:
        return unavailable(
            'HRM returned an approvals list this assistant could not read.'
        )
    if not found:
        return empty(
            'Nothing is waiting for the user to decide.',
            references=(links.approval_queue(),),
        )

    # Only what the caller may actually decide. A tick-box that 400s on submit
    # is worse than an absent one, and in a bulk card it fails quietly: the
    # summary comes back "approved 4 of 6" and the two nobody can explain are
    # the ones whose turn had not come.
    blocked = [row for row in found if not _actionable(row)]
    found = [row for row in found if _actionable(row)]
    if not found:
        return empty(
            f'Nothing is the user\'s to {action} yet. {len(blocked)} request(s) '
            'name them as an approver but are waiting on an earlier approver '
            'first.',
            references=(links.approval_queue(),),
        )

    limit = getattr(getattr(context, 'budget', None), 'max_bulk_items', 0) or 20
    shown = found[:limit]
    trimmed = len(found) - len(shown)

    options = tuple(
        Option(str(_ids(row)[1]), _describe(row), role=ROLE_PICK)
        for row in shown if _ids(row)[1]
    )
    if not options:
        return unavailable(
            'The approval queue could not be read in enough detail to act on. '
            'Point the user at the approvals screen.'
        )

    warnings = [f'This will {action} every request you tick, in one go.']
    if blocked:
        warnings.append(
            f'{len(blocked)} more name you as an approver but are waiting on '
            'an earlier approver, so they are not listed here.'
        )
    if trimmed > 0:
        warnings.append(
            f'Showing the {len(options)} oldest of {len(found)}. '
            f'The remaining {trimmed} are on the approvals screen.'
        )

    fields = ()
    if action == 'reject':
        fields = (
            Field('comments', 'Reason for rejecting', type='textarea',
                  required=True,
                  placeholder='This reason is sent to everyone you reject'),
        )

    card = Interaction(
        kind=Kind.MULTI_CHOICE,
        title=f'Which requests do you want to {action}?',
        summary=f'{len(found)} waiting',
        warnings=tuple(warnings),
        fields=fields,
        options=options + (
            Option(f'{action}_selected', f'{action.capitalize()} selected',
                   Variant.PRIMARY if action == 'approve' else Variant.DANGER),
        ),
        references=links.references(links.approval_queue()),
        arguments={'action': action},
    )

    return proposed(
        f'Nothing has been {action}d. The user is being shown their queue to '
        f'tick the ones they mean. Ask them to choose. Do NOT say anything has '
        f'been decided.',
        card,
        data=found,
    )


def bulk_leave_decision(arguments, context):
    """Apply the selection. Reached only from a confirmed card."""
    action = (arguments.get('action') or 'approve').lower()
    selected = arguments.get('selected') or []
    if not selected:
        return invalid(
            'No requests were selected, so nothing was changed. Tell the user '
            'to tick the ones they want.'
        )

    body = {
        'action': action,
        # LeaveRequest ids here -- not approval ids. See the module docstring.
        'leave_request_ids': [int(i) for i in selected if str(i).isdigit()],
    }
    comments = (arguments.get('comments') or '').strip()
    if comments:
        body['comments'] = comments
    elif action == 'reject':
        return invalid(
            'A reason is required to reject leave, and none was given. Nothing '
            'has been changed.'
        )

    payload = post(f'{MANAGE}/bulk-action/', context, body) or {}
    data = payload.get('data') if isinstance(payload.get('data'), dict) else payload

    total = data.get('total') or len(body['leave_request_ids'])
    succeeded = data.get('succeeded')
    failed = data.get('failed')
    results = data.get('results') or []

    if succeeded is None:
        succeeded = sum(1 for r in results if r.get('success'))
        failed = total - succeeded

    # HRM applies these one at a time in their own savepoints, so a partial
    # outcome is normal and has to be reported as one. "Approved 4 of 6" is the
    # honest sentence; "approved" is not, and the two people whose leave was not
    # approved are the ones who find out.
    sentence = f'{action.capitalize()}d {succeeded} of {total} request(s).'
    if failed:
        reasons = [
            f"- {clean(r.get('employee_name'), 'An employee')}: "
            f"{clean(r.get('message'), 'could not be processed')}"
            for r in results if not r.get('success')
        ][:6]
        sentence += (
            f'\n{failed} could not be done:\n' + '\n'.join(reasons)
        )

    return ok(
        sentence,
        # This one is read twice over: the panel shows it, and `_outcome_message`
        # uses it verbatim when the model cannot be reached. Both are the user.
        note=('Tell the user exactly which ones failed and why.'
              if failed else ''),
        data=data,
        references=links.references(links.approval_queue()),
    )


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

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
    requires=((READ_FEATURE, 'view'),),
    scope=Scope.SELF,
    triggers=('approve', 'approval', 'approvals', 'pending', 'waiting',
              'queue', 'sign', 'authorise', 'authorize', 'team'),
    phrases=('waiting for me', 'my approvals', 'approval queue', 'needs approving',
             'to approve', 'waiting on me'),
    denied_hint=(
        'You are not set up as a leave approver, so there is no approval queue '
        'for you. If that is wrong, your Nexora administrator can grant you '
        'leave-approval:view.'
    ),
))

register_tool(ToolSpec(
    name='approve_leave_request',
    description=(
        "Approve one leave request that is waiting for the user. Use this when "
        "they want to approve, accept or sign off somebody's leave.\n\n"
        "This does NOT approve anything on its own. It shows the user the "
        "request and asks them to confirm. Never say it is approved."
    ),
    summary="Approve someone's leave request (you confirm first)",
    parameters={
        'type': 'object',
        'properties': {
            'employee': {
                'type': 'string',
                'description': (
                    "Whose request, by name or employee id, if the user said. "
                    "Leave it out and they will be shown the queue to pick from."
                ),
            },
            'date': {
                'type': 'string',
                'description': (
                    'A date the leave covers, when the user gave one. It picks '
                    'that request and no other.'
                ),
            },
        },
        'required': [],
    },
    handler=approve_leave,
    preview=approve_leave_preview,
    requires=((ACT_FEATURE, 'approve'),),
    scope=Scope.SELF,
    mutating=True,
    confirm=Confirm.ALWAYS,
    triggers=('approve', 'accept', 'sign', 'authorise', 'authorize', 'leave',
              'request'),
    phrases=('approve the', 'approve leave', 'approve this', "approve rahim's",
             'sign off', 'accept the'),
    denied_hint=(
        'You do not have permission to approve leave. Your Nexora administrator '
        'can grant you employee-leave-management:approve.'
    ),
))

register_tool(ToolSpec(
    name='reject_leave_request',
    description=(
        "Reject one leave request that is waiting for the user. Use this when "
        "they want to reject, decline or refuse somebody's leave.\n\n"
        "This does NOT reject anything on its own. It asks the user for a "
        "reason, which HRM requires, and asks them to confirm."
    ),
    summary="Reject someone's leave request (you give a reason and confirm)",
    parameters={
        'type': 'object',
        'properties': {
            'employee': {
                'type': 'string',
                'description': (
                    "Whose request, by name or employee id, if the user said. "
                    "Leave it out and they will be shown the queue to pick from."
                ),
            },
            'date': {
                'type': 'string',
                'description': (
                    'A date the leave covers, when the user gave one. It picks '
                    'that request and no other.'
                ),
            },
            'reason': {
                'type': 'string',
                'description': 'The reason for rejecting, if the user gave one.',
            },
        },
        'required': [],
    },
    handler=reject_leave,
    preview=reject_leave_preview,
    requires=((ACT_FEATURE, 'reject'),),
    scope=Scope.SELF,
    mutating=True,
    confirm=Confirm.ALWAYS,
    triggers=('reject', 'decline', 'refuse', 'deny', 'turn', 'leave', 'request'),
    phrases=('reject the', 'reject leave', 'decline the', 'turn down',
             'refuse the'),
    denied_hint=(
        'You do not have permission to reject leave. Your Nexora administrator '
        'can grant you employee-leave-management:reject.'
    ),
))

register_tool(ToolSpec(
    name='bulk_leave_decision',
    description=(
        "Approve or reject several leave requests at once. Use this when the "
        "user wants to clear their queue, approve everything, or act on "
        "multiple requests together.\n\n"
        "This does NOT decide anything on its own. It shows the user their "
        "queue to tick, and nothing is preselected."
    ),
    summary='Approve or reject several leave requests at once (you pick which)',
    parameters={
        'type': 'object',
        'properties': {
            'action': {
                'type': 'string',
                'enum': ['approve', 'reject'],
                'description': 'Whether to approve or reject the ones they tick.',
            },
        },
        'required': ['action'],
    },
    handler=bulk_leave_decision,
    preview=bulk_leave_decision_preview,
    requires=((ACT_FEATURE, 'bulk'),),
    scope=Scope.SELF,
    mutating=True,
    confirm=Confirm.ALWAYS,
    triggers=('bulk', 'everything', 'batch', 'several', 'multiple',
              'approve', 'reject', 'clear', 'queue'),
    phrases=('approve all', 'reject all', 'approve everything', 'clear my queue',
             'all of them', 'these requests', 'approve them'),
    denied_hint=(
        'You do not have permission to decide leave in bulk. Your Nexora '
        'administrator can grant you employee-leave-management:bulk.'
    ),
))
