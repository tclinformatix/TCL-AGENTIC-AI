"""``export_report`` -- points at a report page, never generates a file.

Pinned here: only a known report is reachable, the 'export' permission (not
'view') is what gates it, a caller without it is denied rather than handed a
link that would 404 on download, and the reference this returns matches the
frontend's `?report=<slug>` convention exactly.
"""
from django.test import SimpleTestCase

from agent.budget import BUDGETS, Tier
from agent.tools.catalog.reports import export_report
from agent.tools.registry import ToolContext
from agent.tools.results import Status
from authentication.access_client import AccessSnapshot

ADVANCED = BUDGETS[Tier.ADVANCED]


def a_context(permissions=None):
    return ToolContext(
        user=None, user_token='token', conversation_id='c',
        company_reference_id=4, budget=ADVANCED,
        access=AccessSnapshot(
            username='asha',
            permissions=permissions if permissions is not None else {
                'attendance-reports': ['view', 'export'],
            },
            companies=({'id': 4, 'name': 'Tanvir Constructions Ltd'},),
        ),
    )


class KnownReportsTests(SimpleTestCase):

    def test_an_unknown_report_is_invalid_not_a_crash(self):
        result = export_report({'report': 'nonsense'}, a_context())
        self.assertEqual(result.status, Status.INVALID)
        self.assertIn('nonsense', result.text)

    def test_the_known_reports_are_named_in_the_refusal(self):
        result = export_report({'report': 'nonsense'}, a_context())
        self.assertIn('attendance_summary', result.text)
        self.assertIn('payroll_pay_period', result.text)


class PermissionGateTests(SimpleTestCase):

    def test_export_permission_grants_the_link(self):
        result = export_report(
            {'report': 'attendance_summary'},
            a_context(permissions={'attendance-reports': ['view', 'export']}),
        )
        self.assertEqual(result.status, Status.OK)

    def test_view_only_is_not_enough(self):
        """The on-screen preview and the download are two different HRM
        permissions -- 'view' lets someone see the report, 'export' lets
        them download it, and this tool is for the download."""
        result = export_report(
            {'report': 'attendance_summary'},
            a_context(permissions={'attendance-reports': ['view']}),
        )
        self.assertEqual(result.status, Status.DENIED)
        self.assertEqual(result.missing_permissions, ('attendance-reports:export',))

    def test_holding_no_relevant_permission_is_denied(self):
        result = export_report(
            {'report': 'payroll_pay_period'},
            a_context(permissions={'attendance-reports': ['view', 'export']}),
        )
        self.assertEqual(result.status, Status.DENIED)
        self.assertEqual(result.missing_permissions, ('payroll-reports:export',))

    def test_a_missing_access_snapshot_is_never_treated_as_denied(self):
        """The same convention every other tool in this catalogue follows:
        `context.access is None` means the check could not run, not that it
        failed -- see the module's own guard."""
        context = ToolContext(
            user=None, user_token='token', conversation_id='c',
            company_reference_id=4, budget=ADVANCED, access=None,
        )
        result = export_report({'report': 'attendance_summary'}, context)
        self.assertEqual(result.status, Status.OK)


class ReferenceShapeTests(SimpleTestCase):

    def test_the_reference_points_at_the_report_hub_with_its_slug(self):
        result = export_report(
            {'report': 'attendance_summary'},
            a_context(permissions={'attendance-reports': ['view', 'export']}),
        )
        [link] = result.references
        self.assertEqual(link['href'], '/attendance/attendance-reports?report=attendance-summary')
        self.assertEqual(link['label'], 'Attendance summary')

    def test_headcount_movement_points_at_the_employee_reports_hub(self):
        result = export_report(
            {'report': 'headcount_movement'},
            a_context(permissions={'employee-reports': ['view', 'export']}),
        )
        [link] = result.references
        self.assertEqual(link['href'], '/employees/employee-reports?report=headcount-movement')

    def test_payroll_pay_period_points_at_the_payroll_reports_hub(self):
        result = export_report(
            {'report': 'payroll_pay_period'},
            a_context(permissions={'payroll-reports': ['view', 'export']}),
        )
        [link] = result.references
        self.assertEqual(link['href'], '/payroll/payroll-reports?report=payroll-pay-period')

    def test_no_data_and_no_text_promising_a_file_that_was_not_generated(self):
        """The whole design point: this tool never claims to have produced a
        document, only to have pointed at where one can be made."""
        result = export_report(
            {'report': 'attendance_summary'},
            a_context(permissions={'attendance-reports': ['view', 'export']}),
        )
        self.assertNotIn('generated', result.text.lower())
        self.assertNotIn('attached', result.text.lower())
