"""Finding an employee from what a person actually says: a name.

HR does not say "apply leave for TCL10104". They say "apply leave for Rahim",
and until this existed every on-behalf tool here needed the id, so the request
ended in "which employee id?" -- or never reached the tool at all.

HRM's employee list does the matching (fuzzy, phonetic, scoped to the caller's
own companies and locations), so nothing here can surface somebody the caller
could not already see on the employee screen.
"""
import re

from ._http import clean, get, rows

EMPLOYEES = '/api/employee/employee/fetch-employees/'

#: The feature HRM's employee list is guarded by.
FEATURE = 'employee'

#: What an employee id looks like here: letters then digits, e.g. TCL10104.
_ID = re.compile(r'^[A-Za-z]{1,6}[-_]?\d{2,}$')


def looks_like_id(text):
    return bool(_ID.match((text or '').strip()))


def label(row):
    """``"Rahim Uddin (TCL10104, Site Engineer)"``."""
    full_name = (
        row.get('employee_full_name') or row.get('full_name') or row.get('name')
        or ' '.join(str(row.get(key) or '').strip() for key in (
            'employee_first_name', 'employee_middle_name', 'employee_last_name')
        ).strip()
    )
    full_name = ' '.join(str(full_name or '').split()) or 'Employee'
    bits = [clean(row.get('employee_id'))]
    designation = row.get('employee_designation') or row.get('designation')
    if isinstance(designation, dict):
        designation = designation.get('title') or designation.get('name')
    if designation:
        bits.append(str(designation))
    return f"{full_name} ({', '.join(bits)})"


def find_employees(context, term, company_id, limit=8):
    """Employees matching ``term``: ``(rows, problem)``.

    ``rows`` is ``None`` with a ``problem`` sentence when the list could not be
    read. An exact employee-id match is returned alone, so "TCL101" does not
    come back as a choice between TCL101 and TCL1010.
    """
    try:
        payload = get(EMPLOYEES, context, {
            'company_id': company_id, 'search': term, 'page_size': limit,
            'status': 'Active',
        })
    except Exception:
        return None, 'The employee list could not be read, so nobody could be looked up.'

    found = rows(payload, 'employees')
    if found is None:
        return None, 'The employee list could not be read, so nobody could be looked up.'

    found = [row for row in found if isinstance(row, dict) and row.get('employee_id')]
    exact = [row for row in found
             if str(row['employee_id']).casefold() == str(term).strip().casefold()]
    return (exact or found)[:limit], None
