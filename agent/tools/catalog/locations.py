"""The company locations a person works across, listed in full.

There was no tool for this. The only place a location name reached the model
was the scope note in the prompt, which names three and counts the rest -- so
"give me all the location names" was answered with "Head Office, AWT Tower
Project, Ashulia Plant, and 16 other locations", and an apology about the
available tool.

The names come from the access snapshot HRM already issued for this turn: the
locations this person is scoped to are exactly the ones every other answer
here is filtered by. Someone who can see the whole company (a superuser has no
scope list) is read from HRM's location list instead.
"""
from ..registry import Scope, ToolSpec, register_tool
from ..results import empty, layout, ok, unavailable
from ._http import clean, get, rows

LOCATIONS = '/api/business_company/company-location/fetch-all/'

#: HRM clamps ``page_size`` to this.
PAGE_SIZE = 100
MAX_PAGES = 10


def _from_hrm(context, company_id):
    """Every location of one company, all pages. ``None`` if unreadable."""
    collected = []
    for page in range(1, MAX_PAGES + 1):
        payload = get(LOCATIONS, context, {
            'company_id': company_id, 'page_size': PAGE_SIZE, 'page': page,
        })
        found = rows(payload, 'locations', 'company_locations')
        if found is None:
            return None if page == 1 else collected
        collected.extend(row for row in found if isinstance(row, dict))
        body = payload.get('data') if isinstance(payload, dict) and isinstance(
            payload.get('data'), dict) else payload
        total = body.get('count') if isinstance(body, dict) else None
        if not found or not isinstance(total, int) or len(collected) >= total:
            break
    return collected


def _line(row):
    kind = row.get('location_type_display') or row.get('location_type')
    city = row.get('city')
    extra = ', '.join(str(bit) for bit in (kind, city) if bit)
    return f"{clean(row.get('name'))}" + (f' ({extra})' if extra else '')


def list_locations(arguments, context):
    access = getattr(context, 'access', None)
    company_id = getattr(context, 'company_reference_id', None)
    wanted = (arguments.get('search') or '').strip().casefold()

    scoped = list(access.locations_in(company_id)) if access else []
    if not scoped and access is not None:
        scoped = list(access.locations)

    found, whole_company = scoped, False
    if not found and company_id:
        # No scope list: somebody who sees the whole company.
        try:
            found = _from_hrm(context, company_id)
        except Exception:
            found = None
        whole_company = True
        if found is None:
            return unavailable(
                'The location list could not be read from HRM. Tell the user it '
                'could not be retrieved right now.'
            )

    if wanted:
        found = [row for row in found
                 if wanted in str(row.get('name') or '').casefold()]

    if not found:
        return empty(
            'No company locations match that.' if wanted else
            'This user has no company locations assigned.'
        )

    names = sorted(found, key=lambda row: str(row.get('name') or '').casefold())
    covering = ('in the company' if whole_company
                else 'this user has access to')
    return ok(
        f'{len(names)} location(s) {covering}. This is the complete list:\n'
        + '\n'.join(f'- {_line(row)}' for row in names),
        note='This list is complete. If the user asked for all of them, give '
             'every name; do not shorten it to "and N others".',
        data=names,
        display=layout(
            title='Company locations',
            facts=[('Locations', len(names))],
            columns=('Location', 'Type', 'City'),
            rows=[
                [clean(row.get('name')),
                 clean(row.get('location_type_display') or row.get('location_type'), ''),
                 clean(row.get('city'), '')]
                for row in names
            ],
        ),
    )


register_tool(ToolSpec(
    name='list_locations',
    description=(
        "List the company locations (offices, sites, projects, plants) the "
        "user has access to — every one, by name. Use this whenever the user "
        "asks which locations, sites, branches or offices there are, how many, "
        "or for the full list. Returns the complete list, never a sample."
    ),
    summary='List your company locations',
    parameters={
        'type': 'object',
        'properties': {
            'search': {
                'type': 'string',
                'description': 'Only locations whose name contains this.',
            },
        },
        'required': [],
    },
    handler=list_locations,
    scope=Scope.SELF,
    # Not a permission: these are the caller's own scope, already issued to
    # them. Offered by `agent.loop` to anyone who has a scope to list.
    meta=True,
    triggers=('location', 'locations', 'site', 'sites', 'branch', 'branches',
              'office', 'offices', 'plant', 'plants'),
    phrases=('all locations', 'location list', 'location names', 'which locations',
             'how many locations', 'list of locations', 'all the location'),
))
