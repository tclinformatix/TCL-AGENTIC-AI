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


# ---------------------------------------------------------------------------
# Project management, in ERP. Paths copied from the frontend routes under
# `src/app/(admin)/project-management/`, named beside each one.
#
# **Every detail page needs `company_id`.** These pages read it from the query
# string (`useSearchParams().get('company_id')`), and a page that arrives
# without one re-resolves it over the network before it can render -- see
# `boq-items/[boqHeaderId]/page.jsx`, which does a `router.replace` to put it
# back. A link that omits it still works and still looks fine, which is exactly
# why it would never get fixed. So the helpers below take it as an argument
# rather than an option, and `reference()` drops the link entirely if it is
# missing -- a missing link is a visible absence, a slow one is not.
# ---------------------------------------------------------------------------

#: `project/page.jsx`
PROJECTS = '/project-management/project'
#: `project/[projectId]/page.jsx`
PROJECT = '/project-management/project/{code}?company_id={company_id}'
#: `project-works/page.jsx`
PROJECT_WORKS = '/project-management/project-works'
#: `boq-management/page.jsx`
BOQ_LIST = '/project-management/boq-management'
#: `boq-management/boq-items/page.jsx`
BOQ_ITEMS = '/project-management/boq-management/boq-items'
#: `boq-management/boq-items/[boqHeaderId]/page.jsx` -- one BOQ and its lines.
BOQ_DETAIL = '/project-management/boq-management/boq-items/{header_id}?company_id={company_id}'
#: `budget-management/page.jsx`
BUDGET_LIST = '/project-management/budget-management'
#: `budget-management/budget-items/page.jsx`
BUDGET_ITEMS = '/project-management/budget-management/budget-items'
#: `budget-management/budget-items/[budgetHeaderId]/page.jsx` -- one budget,
#: its lines, its versions and the analysis tab.
BUDGET_DETAIL = ('/project-management/budget-management/budget-items/'
                 '{header_id}?company_id={company_id}')

#: The same two pages, told which import to open on. `?bulk_job=` is read by
#: `useBulkJobFocus` and opens the page's bulk history modal expanded on that
#: job.
#:
#: These exist because a bulk import is the one write this assistant performs
#: that **is not finished when it returns**. ERP takes the rows, checks them and
#: stops at VALIDATED with nothing saved, waiting for a person. Saying so in the
#: reply left the user holding a sentence -- "they are being checked in ERP" --
#: with no way to reach the thing being described, and the rows would sit
#: unconfirmed until they expired. So the job id travels in the redirect and the
#: page opens on it.
BOQ_DETAIL_JOB = (BOQ_DETAIL + '&bulk_job={job_id}')
BUDGET_DETAIL_JOB = (BUDGET_DETAIL + '&bulk_job={job_id}')


def reference(label, template, record=False, **values):
    """One link, or ``None`` when it cannot be built.

    Returning ``None`` for a missing id rather than rendering
    ``/leave-management/my-leave-requests/None`` is the whole reason this is a
    function. A link to a record that does not exist is worse than no link: it
    looks authoritative, and the 404 it leads to reads to the user as their
    leave request having vanished.

    ``record=True`` marks a link that points at **one particular record that
    has just been created**, as opposed to the list page it lives on. Only
    those are followed automatically after a confirmed write (see
    :meth:`agent.runtime.AgentRuntime.stream_outcome`); taking somebody to a
    list they were already looking at is a redirect that reads as a glitch.
    The distinction is made here rather than in the runtime because this module
    is the one that knows which template is a detail page -- sniffing the href
    for a ``{id}`` segment would work until the first route that does not have
    one.
    """
    # An empty value is the same failure as a missing one, and it arrives by
    # the same route: `something.get('id') or ''`. It renders as a URL that
    # looks plausible -- `?company_id=&bulk_job=` -- and lands on a page that
    # cannot find what it was sent for. `None` is caught below because
    # `format` turns it into the four letters; `''` leaves no trace at all, so
    # it has to be caught here, before substitution.
    if any(value is None or str(value).strip() == '' for value in values.values()):
        return None
    try:
        href = template.format(**values) if values else template
    except (KeyError, IndexError):
        return None
    if '{' in href or 'None' in href:
        return None
    link = {'label': label, 'href': href}
    if record:
        link['record'] = True
    return link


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


# ---------------------------------------------------------------------------
# Project management
#
# The three detail helpers here are ``record=True`` and the leave ones above
# are not, which is a decision rather than an oversight. Applying for leave
# ends on the page the user was already on and the card beneath the reply is
# the thing they want next; creating a project or a BOQ ends somewhere they
# have never been, with nothing on it yet, and being taken there is the
# difference between "it worked" and "where did it go".
# ---------------------------------------------------------------------------

def projects(label='Projects'):
    return reference(label, PROJECTS)


def project(code, company_id, label=None):
    return reference(label or 'Open this project', PROJECT, record=True,
                     code=code, company_id=company_id)


def project_works(label='Project works'):
    return reference(label, PROJECT_WORKS)


def boq_list(label='BOQ management'):
    return reference(label, BOQ_LIST)


def boq_items(label='BOQ items'):
    return reference(label, BOQ_ITEMS)


def boq(header_id, company_id, label='Open this BOQ'):
    return reference(label, BOQ_DETAIL, record=True,
                     header_id=header_id, company_id=company_id)


def budget_list(label='Budget management'):
    return reference(label, BUDGET_LIST)


def budget_items(label='Budget items'):
    return reference(label, BUDGET_ITEMS)


def budget(header_id, company_id, label='Open this budget'):
    return reference(label, BUDGET_DETAIL, record=True,
                     header_id=header_id, company_id=company_id)


# Inventory and requisitions, in ERP. Paths from the frontend routes under
# `src/app/(admin)/inventory-management/` and `requisition-management/`. The
# material issue detail page reads `?company=` (not `company_id`) --
# `material-issue/[id]/page.jsx`.
ITEMS = '/inventory-management/item'
STOCK_MANAGEMENT = '/inventory-management/stock-management'
STOCK_TRANSFERS = '/inventory-management/stock-transfer'
MATERIAL_ISSUES = '/inventory-management/material-issue'
MATERIAL_ISSUE = '/inventory-management/material-issue/{id}?company={company_id}'
REQUISITIONS = '/requisition-management/requisition-list'


def items(label='Items'):
    return reference(label, ITEMS)


def stock_management(label='Stock management'):
    return reference(label, STOCK_MANAGEMENT)


def stock_transfers(label='Stock transfers'):
    return reference(label, STOCK_TRANSFERS)


def material_issues(label='Material issues'):
    return reference(label, MATERIAL_ISSUES)


def material_issue(issue_id, company_id, label='Open this material issue'):
    return reference(label, MATERIAL_ISSUE, record=True,
                     id=issue_id, company_id=company_id)


def requisitions(label='Requisitions'):
    return reference(label, REQUISITIONS)


def boq_job(header_id, company_id, job_id, label='Review the import'):
    """The BOQ, with the import waiting for confirmation open on it."""
    return reference(label, BOQ_DETAIL_JOB, record=True, header_id=header_id,
                     company_id=company_id, job_id=job_id)


def budget_job(header_id, company_id, job_id, label='Review the budget lines'):
    """The budget, with the import waiting for confirmation open on it."""
    return reference(label, BUDGET_DETAIL_JOB, record=True, header_id=header_id,
                     company_id=company_id, job_id=job_id)


# ---------------------------------------------------------------------------
# Report hub pages (Phase 7, `agent.reporting`). Each domain's page --
# `src/app/(admin)/attendance/attendance-reports/page.jsx` and its siblings --
# is a thin wrapper around the frontend's `ReportHub` component, which reads
# `?report=<slug>` as the URL-addressable "which report is open" state (that
# component's own comment: "so the URL is shareable"). `export_report`
# (`agent/tools/catalog/reports.py`) never fetches a file itself, exactly
# like every other tool in this module never invents a URL -- it only points
# at the page where the real period/filter controls and the PDF/Excel
# download already live, built from the same `report_engine` slugs HRM's own
# `dashboard/manifest/catalog.py::Export` entries name.
ATTENDANCE_REPORT_HUB = '/attendance/attendance-reports?report={slug}'
EMPLOYEE_REPORT_HUB = '/employees/employee-reports?report={slug}'
PAYROLL_REPORT_HUB = '/payroll/payroll-reports?report={slug}'


def report_hub(template, slug, label):
    return reference(label, template, slug=slug)
