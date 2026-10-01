"""Finding a project and its works.

The entry point for everything else in this package: a BOQ hangs off a project
work, a budget hangs off a BOQ line, and a person asking about any of them says
the project's name rather than its code. `Project`'s primary key is a generated
string (`RVT-abc-1`), so "the Purbachal bridge one" has to be turned into one
before anything else can be asked.

Both tools are `Scope.COMPANY`: ERP has no location dimension on a project, and
`fetch-projects` already narrows to the caller's own locations server-side.
"""
from agent import links

from ...registry import Scope, ToolSpec, register_tool
from ...results import empty, invalid, layout, ok, unavailable
from .._erp_http import clean, fetch_all, get, money, name, rows, total_count
from ._find import ProjectProblem, resolve_project, search_projects
from ._scope import CompanyAmbiguous, CompanyUnavailable, company_problem, resolve_company

PROJECTS = '/api/project-management/projects/fetch-projects/'
WORKS = '/api/project-management/project-works/fetch-project-works/'

#: How many rows a result may name before it stops being readable. Past this
#: the assistant says how many there are and points at the page, which is what
#: a person wanted anyway -- nobody reads the fortieth line of a chat bubble.
LIST_LIMIT = 100


def find_project(arguments, context):
    """Projects in this company, optionally narrowed by a search term."""
    try:
        company_id = resolve_company(context, arguments.get('company'))
    except (CompanyUnavailable, CompanyAmbiguous) as exc:
        return company_problem(exc)

    term = (arguments.get('search') or '').strip()
    truncated = False
    if term:
        found = search_projects(context, company_id, term, fetch=get)
        total = len(found or ())
    else:
        # Every page: "list all projects" answered from the first fifty was a
        # list that silently stopped.
        found, total, truncated = fetch_all(
            PROJECTS, context, {'company_id': company_id}, 'projects', fetch=get)
    if found is None:
        return unavailable(
            "ERP returned a project list this assistant could not read. Tell "
            "the user their projects could not be retrieved."
        )

    wanted = f' matching "{term}"' if term else ''
    if not found:
        return empty(
            f'There are no projects{wanted} in this company.',
            references=(links.projects(),),
        )

    total = max(total, len(found))
    lines = []
    for row in found[:LIST_LIMIT]:
        code = clean(row.get('project_code'))
        parts = [f"- {clean(row.get('project_name'))} ({code})"]
        if row.get('project_type_name'):
            parts.append(clean(row.get('project_type_name')))
        if row.get('location_name'):
            parts.append(clean(row.get('location_name')))
        if row.get('project_value'):
            parts.append(f"value {money(row.get('project_value'))}")
        works = row.get('works_count')
        if works is not None:
            parts.append(f'{works} work(s)')
        lines.append(', '.join(parts))

    more = f'\n(and {total - LIST_LIMIT} more)' if total > LIST_LIMIT else ''
    if truncated:
        more += (f'\nOnly the first {len(found)} of {total} could be read; the '
                 f'rest are on the Projects screen.')

    # One deep link per project only when there are few enough for a rail of
    # chips to help rather than to be a wall -- the same threshold the leave
    # tools use, and for the same reason.
    chips = ()
    if len(found) <= 3:
        chips = links.references(*[
            links.project(row.get('project_code'), company_id,
                          label=clean(row.get('project_name')))
            for row in found
        ])

    return ok(
        f'{total} project(s){wanted}:\n' + '\n'.join(lines) + more,
        data=found,
        references=links.references(*chips, links.projects()),
        display=layout(
            title=f'Projects{wanted}',
            facts=[('Projects', total)],
            columns=('Project', 'Code', 'Type', 'Location', 'Works'),
            align=('', '', '', '', 'right'),
            rows=[
                (clean(row.get('project_name')), clean(row.get('project_code')),
                 clean(row.get('project_type_name'), ''),
                 clean(row.get('location_name'), ''),
                 '' if row.get('works_count') is None else row.get('works_count'))
                for row in found
            ],
            total=total,
        ),
    )


def project_works(arguments, context):
    """The works under one project — what a BOQ actually attaches to."""
    try:
        company_id = resolve_company(context, arguments.get('company'))
    except (CompanyUnavailable, CompanyAmbiguous) as exc:
        return company_problem(exc)

    # Whatever the user called it: a name, a short name or a code.
    try:
        code = resolve_project(context, company_id, arguments.get('project'))
    except ProjectProblem as exc:
        return invalid(exc.message, note=exc.note)

    # `project`, NOT `project_code`. ERP's `fetch-project-works` reads the
    # parameter under that name (`project_work/views.py:67`) and silently
    # ignores anything else -- so the wrong name does not error, it returns
    # every work in the company. That is the worst shape a bug can take here:
    # "203 works under Claude E2E Test Bridge", listing another project's
    # works, correctly formatted and entirely wrong. The neighbouring BOQ
    # endpoints really do use `project_code`, which is how this was missed.
    payload = get(WORKS, context, {
        'company_id': company_id, 'project': code, 'page_size': 50,
    })
    found = rows(payload, 'project_works', 'works')
    if found is None:
        return unavailable(
            "ERP returned a project work list this assistant could not read."
        )
    if not found:
        return empty(
            f'Project {code} has no works yet. A BOQ attaches to a work, so '
            f'one has to exist before a BOQ can be created.',
            references=(links.project_works(),),
        )

    total = total_count(payload, found)
    lines = []
    for row in found[:LIST_LIMIT]:
        parts = [
            f"- {clean(row.get('project_work_name'))} "
            f"({clean(row.get('project_work_id'))})",
            clean(row.get('status_display') or row.get('project_work_status')),
        ]
        if row.get('expected_delivery_date'):
            parts.append(f"due {clean(row.get('expected_delivery_date'))}")
        # Whether a BOQ already exists decides what can happen next: one BOQ
        # header per work is a database constraint, so "it already has one" is
        # the difference between creating and adding to.
        parts.append('has a BOQ' if row.get('boq_header_pk') else 'no BOQ yet')
        lines.append(', '.join(parts))

    more = f'\n(and {total - LIST_LIMIT} more)' if total > LIST_LIMIT else ''

    return ok(
        f'{total} work(s) under project {code}:\n' + '\n'.join(lines) + more,
        data=found,
        references=links.references(
            links.project(code, company_id), links.project_works(),
        ),
    )


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

COMPANY_ARG = {
    'type': 'string',
    'description': (
        'Which company, by name. Only needed if the user works in more than '
        'one and has said which.'
    ),
}

register_tool(ToolSpec(
    name='find_project',
    description=(
        "List or search the projects in ERP. Use this whenever the user "
        "mentions a project by name and you need its code, or asks what "
        "projects exist.\n\n"
        "Project codes look like RVT-abc-1 and are generated by ERP. You "
        "cannot guess one -- always look it up here before using a tool that "
        "needs a project code."
    ),
    summary='Find a project and its code',
    service='erp',
    parameters={
        'type': 'object',
        'properties': {
            'search': {
                'type': 'string',
                'description': 'Part of the project name, code or short name.',
            },
            'company': COMPANY_ARG,
        },
        'required': [],
    },
    handler=find_project,
    requires=(('project', 'view'),),
    scope=Scope.COMPANY,
    triggers=('project', 'projects', 'site', 'job', 'contract', 'scheme'),
    phrases=('what projects', 'which project', 'find the project',
             'list projects', 'project called', 'our projects'),
))

register_tool(ToolSpec(
    name='project_works',
    description=(
        "List the works (packages) under one project, and whether each already "
        "has a BOQ. Use this after find_project when the user asks what is "
        "under a project, or when you need a work to attach a BOQ to."
    ),
    summary='List the works under a project',
    service='erp',
    parameters={
        'type': 'object',
        'properties': {
            'project': {
                'type': 'string',
                'description': (
                    'Which project, as the user said it — its name, its short '
                    'name or its code. Pass their words; this looks it up.'
                ),
            },
            'company': COMPANY_ARG,
        },
        'required': ['project'],
    },
    handler=project_works,
    requires=(('project-works', 'view'),),
    scope=Scope.COMPANY,
    triggers=('work', 'works', 'package', 'packages', 'scope', 'breakdown'),
    phrases=('project works', 'works under', 'work packages',
             'what work', 'parts of the project'),
))
