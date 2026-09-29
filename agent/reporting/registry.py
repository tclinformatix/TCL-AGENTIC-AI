"""Which reports ``export_report`` may point at.

Architecture.md's own wording: "uses the manifest's ``Export`` entries
(existing ``report_engine`` paths with their own ``<domain>-reports:export``
permission) and returns a link reference built in ``links.py``. It does not
generate any files itself."

**Written out here, not fetched from HRM's manifest at call time.** HRM
already has a live `GET /api/dashboard/manifest/` that lists every ``Export``
entry a caller may use (`dashboard/manifest/catalog.py::Widget.serialize`,
filtered by ``context.has(export.feature, export.action)`` per widget) --
but that endpoint returns a caller's whole dashboard, tabs and widgets and
all, and this tool needs exactly one fact per report: which permission
guards it and which page it lives on. Parsing a widget tree to recover three
strings this module can simply state is the same reasoning
``agent.tools.catalog.erp.analytics._REQUIRES`` gives for writing ERP's
permission pairs out by hand rather than introspecting them: a change to
either side has to touch this file too, and cannot pass unnoticed. Three
reports to start, chosen because they are the domains this rollout's
``query_dataset``/``query_erp_dataset`` already cover end to end -- widening
this list is adding a line, the same shape as ``_DATASETS`` growing in
:mod:`agent.tools.catalog.datasets`.

Every slug and feature name here is copied from a real, existing
``Export`` entry in HRM's ``dashboard/manifest/catalog.py`` -- named beside
each one, the same discipline :mod:`agent.links` already holds itself to for
copying HRM's page routes.
"""
from collections import namedtuple

from .. import links

#: ``feature`` is checked with ``AccessSnapshot.has(feature, 'export')`` --
#: HRM's own reports guard every export view with
#: ``@require_permission([feature], ['export'])`` (e.g.
#: ``attendance/reports/base.py``), never ``'view'``, which only gates the
#: on-screen preview.
Report = namedtuple('Report', ('label', 'feature', 'hub', 'slug'))

#: Name the model uses -> what it takes to point at that report.
_REPORTS = {
    'attendance_summary': Report(
        label='Attendance summary', feature='attendance-reports',
        hub=links.ATTENDANCE_REPORT_HUB, slug='attendance-summary',
    ),
    'headcount_movement': Report(
        label='Headcount movement', feature='employee-reports',
        hub=links.EMPLOYEE_REPORT_HUB, slug='headcount-movement',
    ),
    'payroll_pay_period': Report(
        label='Payroll pay period', feature='payroll-reports',
        hub=links.PAYROLL_REPORT_HUB, slug='payroll-pay-period',
    ),
}


def known():
    return tuple(sorted(_REPORTS))


def report_for(name):
    """The :class:`Report` for ``name``, or ``None`` when it is not one of
    the reports this tool knows about."""
    return _REPORTS.get(name)
