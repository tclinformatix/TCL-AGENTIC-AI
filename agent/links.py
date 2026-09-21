"""Where in Nexora an answer points.

The assistant is told, in rule 4 of the honesty contract, to "point the user to
the right screen in Nexora". Until now it had to do that in prose, which meant
either a vague gesture at a menu or a made-up URL -- and a made-up URL with a
made-up leave id in it looks exactly like a real one.

So links are built here, in Python, from ids that came back from HRM, and
travel beside the text rather than inside it. Three consequences, and all three
are the point:

* **The model never writes a URL**, so it cannot invent a record to link to.
* **The frontend never renders model output as markup.** Its stated policy --
  a language model's output is untrusted input -- survives intact, because what
  it renders as a link is a structured reference this module produced.
* **A link is checkable.** A reference carries the id it was built from, so a
  wrong link is a bug with a stack trace rather than a sentence that reads fine.

**Every path is relative.** HRM makes the same promise about its own deep links
and has a test pinning it (`test_every_deep_link_is_relative`), for the good
reason that this suite runs on several hosts -- a developer's LAN address, a
staging box, production -- and an absolute URL baked at one of them is a link
that takes staging users to production data. The browser resolves these against
whatever origin it is already on.

The templates below are **copied from HRM's own**, named beside each one. That
is deliberate duplication: HRM does not expose its link registry over the mesh,
and inventing a parallel set of paths here would mean two places that decide
where leave lives, drifting apart the first time a route is renamed. Copying
them with their source named at least makes the drift findable.
"""

#: The employee's own leave. `dashboard/providers/self_service.py:595`.
MY_LEAVE_REQUESTS = '/leave-management/my-leave-requests'
MY_LEAVE_REQUEST = '/leave-management/my-leave-requests/{id}'
#: The balance tab of the same page. `?tab=` is read by `useTabState`, which
#: preserves company scope and clears every other parameter -- so this must not
#: carry filters, they would be dropped on the first tab click anyway.
MY_LEAVE_BALANCE = '/leave-management/my-leave-requests?tab=balance'
#: Opens the apply form. The page is otherwise modal-only, with no URL that
#: reaches the form, so this parameter exists for the assistant's benefit and
#: is handled in `my-leave-requests/page.jsx`.
APPLY_FOR_LEAVE = '/leave-management/my-leave-requests?action=apply'

#: The approver and HR view. `dashboard/approvals/descriptors.py:83`.
LEAVE_QUEUE = '/leave-management/employee-leave-management'
LEAVE_REQUEST = '/leave-management/employee-leave-management/{id}'

#: Balances across employees, for HR.
LEAVE_BALANCES = '/leave-management/leave-balance'
#: Leave types and their rules.
LEAVE_POLICIES = '/leave-management/leave-policy'

#: The personal workspace, which carries the leave card and the calendar.
#: `/dashboards/workspace` is a redirect stub; linking to it costs a round trip.
MY_WORKSPACE = '/dashboards/analytics'


def reference(label, template, **values):
    """One link, or ``None`` when it cannot be built.

    Returning ``None`` for a missing id rather than rendering
    ``/leave-management/my-leave-requests/None`` is the whole reason this is a
    function. A link to a record that does not exist is worse than no link: it
    looks authoritative, and the 404 it leads to reads to the user as their
    leave request having vanished.
    """
    try:
        href = template.format(**values) if values else template
    except (KeyError, IndexError):
        return None
    if '{' in href or 'None' in href:
        return None
    return {'label': label, 'href': href}


def references(*candidates):
    """Drop the ones that could not be built, keep the order."""
    return tuple(candidate for candidate in candidates if candidate)


# ---------------------------------------------------------------------------
# The ones the leave tools use, named so a handler reads as prose
# ---------------------------------------------------------------------------

def my_requests(label='My leave requests'):
    return reference(label, MY_LEAVE_REQUESTS)


def my_request(request_id, label='View this request'):
    return reference(label, MY_LEAVE_REQUEST, id=request_id)


def my_balance(label='My leave balance'):
    return reference(label, MY_LEAVE_BALANCE)


def apply_form(label='Apply for leave'):
    return reference(label, APPLY_FOR_LEAVE)


def approval_queue(label='Leave approvals'):
    return reference(label, LEAVE_QUEUE)


def leave_request(request_id, label='Open this request'):
    return reference(label, LEAVE_REQUEST, id=request_id)


def balances(label='Employee leave balances'):
    return reference(label, LEAVE_BALANCES)


def policies(label='Leave types'):
    return reference(label, LEAVE_POLICIES)
