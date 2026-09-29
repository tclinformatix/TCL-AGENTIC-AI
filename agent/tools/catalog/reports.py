"""``export_report``: point at a report, never generate one.

Phase 7 (architecture.md): "uses the manifest's ``Export`` entries...and
returns a link reference built in ``links.py``. It does not generate any
files itself." HRM's own export views (``report_engine``) return a PDF or
Excel file synchronously, as bytes, from an authenticated browser request --
there is no download-id to poll and no file this service could fetch on the
model's behalf without holding the user's session in a way nothing else in
this codebase does. So this tool does exactly what every other reference in
:mod:`agent.links` does: it names a page, not a document, and the person
opens it, picks the real period/filters HRM's own report screen offers, and
downloads the file themselves.

Not mutating -- nothing changes, the same way a ``query_dataset`` lookup
does not -- so there is no card, no preview, no confirmation. The model
calls it, gets a reference chip, and says which report it pointed at.
"""
from ..registry import Scope, ToolSpec, register_tool
from ..results import denied, invalid, ok
from ... import links
from ...reporting.registry import known, report_for


def export_report(arguments, context):
    name = arguments.get('report')
    report = report_for(name)
    if report is None:
        available = ', '.join(known()) or 'none'
        return invalid(
            f"{name!r} is not a report this can point to. Reports available: "
            f"{available}."
        )

    # HRM guards the actual PDF/Excel download with the 'export' action, not
    # 'view' -- see the registry's own docstring. Checked here, before
    # building a link, for the same reason `query_erp_dataset` pre-checks
    # its own per-dataset permission: a person who can see the report on
    # screen but not export it should be told that plainly, not handed a
    # link to a page that will refuse the download after they have clicked
    # through to it.
    if context.access is not None and not context.access.has(report.feature, 'export'):
        return denied(
            f"{report.label} needs a permission you don't hold.",
            missing_permissions=(f'{report.feature}:export',),
        )

    link = links.report_hub(report.hub, report.slug, report.label)
    return ok(
        f"Here is the {report.label.lower()} report -- open it to choose the "
        f"period and download it as PDF or Excel.",
        references=(link,),
    )


register_tool(ToolSpec(
    name='export_report',
    description=(
        "Point the user at a report they can download as PDF or Excel -- "
        "this never generates the file itself, it opens the report screen "
        "where they choose the period and export it. Reports: "
        "attendance_summary ('attendance report', 'export attendance', "
        "'download attendance summary'), headcount_movement ('headcount "
        "report', 'export headcount movement', 'joiners and leavers "
        "report'), payroll_pay_period ('payroll report', 'export payroll', "
        "'payroll pay period report'). Use this when the user asks to "
        "export, download or print a report -- not for a quick number, "
        "which query_dataset already answers without leaving the chat."
    ),
    summary='Point you to a report you can export as PDF or Excel',
    parameters={
        'type': 'object',
        'properties': {
            'report': {'type': 'string', 'enum': list(known())},
        },
        'required': ['report'],
    },
    handler=export_report,
    requires=(
        ('attendance-reports', 'export'),
        ('employee-reports', 'export'),
        ('payroll-reports', 'export'),
    ),
    requires_mode='any',
    scope=Scope.REFERENCE,
    triggers=('report', 'export', 'download', 'pdf', 'excel'),
    phrases=(
        'attendance report', 'headcount report', 'payroll report',
        'export attendance', 'export payroll', 'export headcount',
        'download report', 'download as pdf', 'download as excel',
    ),
))
