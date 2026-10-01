"""``query_dataset``, against the shape HRM's ``ai_access`` endpoint returns.

HRM's own tests (``tests/ai_access_test_cases/`` in that repo) prove the
endpoint scopes and formats correctly; these prove this side reads what it
sends back the same disciplined way every other handler in this catalogue
does -- an unknown dataset or period refused before any call is made, a
missing ``totals`` reported as empty rather than crashing, the text built in
Python rather than handed to the model as JSON.
"""
import copy
from datetime import date
from unittest import mock

from django.test import SimpleTestCase

from agent.budget import BUDGETS, Tier
from agent.tools.catalog import datasets
from agent.tools.registry import ToolContext
from agent.tools.results import Status
from authentication.access_client import AccessSnapshot

STANDARD = BUDGETS[Tier.STANDARD]


def a_context(**kwargs):
    kwargs.setdefault('user', None)
    kwargs.setdefault('user_token', 'token')
    kwargs.setdefault('conversation_id', 'c')
    kwargs.setdefault('company_reference_id', 4)
    kwargs.setdefault('budget', STANDARD)
    kwargs.setdefault('access', AccessSnapshot(
        username='asha',
        permissions={'hr-dashboard': ['view']},
        companies=({'id': 4, 'name': 'Tanvir Constructions Ltd'},),
    ))
    return ToolContext(**kwargs)


ENVELOPE = {
    'data': {
        'totals': {
            'employees': 5, 'present': 20, 'absent': 2, 'late': 1,
            'on_leave': 0, 'working_days': 25, 'rate': 91.3,
            'rate_display': '91.3%', 'coverage': 96.0,
        },
        'watchlist': [{'employee_name': 'Rahim', 'rate': 40.0}],
        'data_quality': {'coverage_is_low': False},
    },
}


class QueryDatasetTests(SimpleTestCase):

    def _run(self, arguments, payload=ENVELOPE):
        with mock.patch.object(datasets, 'get', return_value=payload) as mocked:
            result = datasets.query_dataset(arguments, a_context())
            return result, mocked

    def test_an_unknown_dataset_is_refused_before_any_call_is_made(self):
        result, mocked = self._run({'dataset': 'payroll_totals'})
        self.assertEqual(result.status, Status.INVALID)
        mocked.assert_not_called()

    def test_an_unknown_period_is_refused_before_any_call_is_made(self):
        result, mocked = self._run(
            {'dataset': 'attendance_summary', 'period': 'next_tuesday'}
        )
        self.assertEqual(result.status, Status.INVALID)
        mocked.assert_not_called()

    def test_a_recognised_dataset_and_period_are_reported(self):
        result, _ = self._run(
            {'dataset': 'attendance_summary', 'period': 'this_month'}
        )
        self.assertEqual(result.status, Status.OK)
        self.assertIn('91.3%', result.text)
        self.assertIn('20 present-days of 25 owed', result.text)

    def test_the_period_kind_reaches_hrm_as_resolved_dates_not_the_word(self):
        """Python resolves the kind; HRM never sees the word 'this_month'."""
        _, mocked = self._run({'dataset': 'attendance_summary', 'period': 'this_month'})
        sent_params = mocked.call_args[0][2]
        self.assertIn('date_from', sent_params)
        self.assertIn('date_to', sent_params)
        self.assertNotIn('this_month', sent_params.values())

    def test_default_period_is_this_month(self):
        result, _ = self._run({'dataset': 'attendance_summary'})
        self.assertEqual(result.status, Status.OK)

    def test_missing_totals_is_reported_as_empty_not_a_crash(self):
        result, _ = self._run(
            {'dataset': 'attendance_summary'}, payload={'data': {}},
        )
        self.assertEqual(result.status, Status.EMPTY)

    def test_an_unreachable_hrm_is_reported_as_unavailable(self):
        with mock.patch.object(datasets, 'get', side_effect=Exception('down')):
            result = datasets.query_dataset(
                {'dataset': 'attendance_summary'}, a_context(),
            )
        self.assertEqual(result.status, Status.UNAVAILABLE)

    def test_low_coverage_is_named_rather_than_presented_as_reliable(self):
        low = {
            'data': {
                'totals': ENVELOPE['data']['totals'],
                'watchlist': [],
                'data_quality': {'coverage_is_low': True},
            },
        }
        result, _ = self._run({'dataset': 'attendance_summary'}, payload=low)
        self.assertIn('very little recorded data', result.text)

    def test_the_total_is_never_recomputed_here_only_relayed(self):
        """The rate is HRM's, verbatim -- this handler must not do arithmetic
        on it, per the project rule that only Python computes figures and only
        once, in the service that owns the data."""
        result, _ = self._run({'dataset': 'attendance_summary'})
        self.assertIn('91.3%', result.text)
        self.assertNotIn('91.30000', result.text)


MY_ATTENDANCE_ENVELOPE = {
    'data': {
        'totals': {
            'present': 4, 'absent': 1, 'late': 0, 'on_leave': 0,
            'working_days': 5, 'rate': 80.0, 'rate_display': '80.0%',
        },
    },
}


class MyAttendanceDatasetTests(SimpleTestCase):
    """``my_attendance`` -- the caller's own attendance, never the
    population's. Added after a real conversation asked "tell me about my
    attendance" and got ``attendance_summary``'s company-wide figure back
    instead; see ``dashboard/providers/self_service.py::MyAttendanceProvider``
    (HRM repo) and this module's own tool description for the fix."""

    def _run(self, arguments, payload=MY_ATTENDANCE_ENVELOPE):
        with mock.patch.object(datasets, 'get', return_value=payload) as mocked:
            result = datasets.query_dataset(arguments, a_context())
            return result, mocked

    def test_reported_as_yours_not_the_populations(self):
        result, _ = self._run({'dataset': 'my_attendance'})
        self.assertEqual(result.status, Status.OK)
        self.assertIn('Your attendance', result.text)
        self.assertIn('80.0%', result.text)
        self.assertIn('4 present-days of 5 owed', result.text)

    def test_the_reply_never_mentions_locations_or_a_population(self):
        """The exact failure the real conversation hit: a shared formatter
        with `attendance_summary` would have been an easy way to
        reintroduce "across your N locations" language, which means
        something different for one person's own record than it does for a
        population figure -- this dataset has no such note at all."""
        result, _ = self._run({'dataset': 'my_attendance'})
        self.assertNotIn('locations', result.text.lower())
        self.assertNotIn('population', result.text.lower())

    def test_missing_totals_is_reported_as_empty_not_a_crash(self):
        result, _ = self._run({'dataset': 'my_attendance'}, payload={'data': {}})
        self.assertEqual(result.status, Status.EMPTY)

    def test_group_by_is_refused_for_my_attendance(self):
        result, mocked = self._run({'dataset': 'my_attendance', 'group_by': 'department'})
        self.assertEqual(result.status, Status.INVALID)
        mocked.assert_not_called()

    def test_compare_is_refused_for_my_attendance(self):
        result, mocked = self._run({'dataset': 'my_attendance', 'compare': 'previous_period'})
        self.assertEqual(result.status, Status.INVALID)
        mocked.assert_not_called()


MY_PAYSLIPS_ENVELOPE = {
    'data': {
        'periods': [
            {'pay_period_id': 2, 'payroll_run_id': 22, 'period_name': 'July 2026',
             'from': '2026-07-01', 'to': '2026-07-31', 'payment_date': '2026-08-05',
             'net_salary': 45000.0, 'is_paid': True, 'status': 'CLOSED', 'run_status': 'PAID'},
            {'pay_period_id': 1, 'payroll_run_id': 11, 'period_name': 'June 2026',
             'from': '2026-06-01', 'to': '2026-06-30', 'payment_date': '2026-07-05',
             'net_salary': 44000.0, 'is_paid': True, 'status': 'CLOSED', 'run_status': 'PAID'},
        ],
        'count': 2,
    },
}


class MyPayslipsDatasetTests(SimpleTestCase):
    """``my_payslips`` -- the caller's own most recent statement, never a
    colleague's and never a period the model chose. Added alongside
    ``my_pay_forecast`` after a live audit found both refused outright --
    see ``dashboard/providers/self_service.py::MyPayslipsProvider`` (HRM
    repo) and this module's own tool description."""

    def _run(self, arguments, payload=MY_PAYSLIPS_ENVELOPE):
        with mock.patch.object(datasets, 'get', return_value=payload) as mocked:
            result = datasets.query_dataset(arguments, a_context())
            return result, mocked

    def test_reports_the_most_recent_period_first(self):
        result, _ = self._run({'dataset': 'my_payslips'})
        self.assertEqual(result.status, Status.OK)
        self.assertIn('July 2026', result.text)
        self.assertIn('45,000.00', result.text)
        self.assertIn('paid', result.text)

    def test_an_empty_list_is_reported_as_empty_not_a_crash(self):
        result, _ = self._run(
            {'dataset': 'my_payslips'}, payload={'data': {'periods': [], 'count': 0}},
        )
        self.assertEqual(result.status, Status.EMPTY)

    def test_group_by_is_refused_for_my_payslips(self):
        result, mocked = self._run({'dataset': 'my_payslips', 'group_by': 'department'})
        self.assertEqual(result.status, Status.INVALID)
        mocked.assert_not_called()

    def test_compare_is_refused_for_my_payslips(self):
        result, mocked = self._run({'dataset': 'my_payslips', 'compare': 'previous_period'})
        self.assertEqual(result.status, Status.INVALID)
        mocked.assert_not_called()


MY_PAY_FORECAST_ENVELOPE = {
    'data': {
        'pay_period': {'id': 3, 'name': 'August 2026', 'from': '2026-08-01',
                        'to': '2026-08-31', 'payment_date': None, 'status': 'OPEN'},
        'has_forecast': True,
        'gross': 50000.0,
        'daily_wage': 1666.67,
        'scope': {'location': 'Alpha HQ', 'department': 'Engineering'},
        'day_counts': {'present': 20, 'absent': 1},
        'rules_in_force': [],
        'attendance_deductions': [],
        'attendance_deduction_total': 1666.67,
        'upcoming_recoveries': {'loans': [], 'advances': [], 'loan_total': 0,
                                 'advance_total': 500.0, 'total': 500.0},
        'projected_before_tax': 47833.33,
        'excludes': ['tax', 'statutory_deductions', 'allowances', 'bonuses'],
        'disclaimer': 'An estimate...',
    },
}

MY_PAY_FORECAST_NO_STRUCTURE_ENVELOPE = {
    'data': {
        'has_forecast': False,
        'reason': 'You have no salary structure covering this pay period, so '
                   'there is no daily wage to price your attendance against.',
        'pay_period': {'id': 3, 'name': 'August 2026', 'from': '2026-08-01',
                        'to': '2026-08-31', 'status': 'OPEN'},
    },
}


class MyPayForecastDatasetTests(SimpleTestCase):
    """``my_pay_forecast`` -- the caller's own attendance-priced estimate,
    always for the pay period covering today, never a period the model
    picked (``MyPayForecastProvider`` takes no date-range parameter -- see
    the HRM provider and this module's own tool description)."""

    def _run(self, arguments, payload=MY_PAY_FORECAST_ENVELOPE):
        with mock.patch.object(datasets, 'get', return_value=payload) as mocked:
            result = datasets.query_dataset(arguments, a_context())
            return result, mocked

    def test_reports_the_projected_total_and_what_it_excludes(self):
        result, _ = self._run({'dataset': 'my_pay_forecast'})
        self.assertEqual(result.status, Status.OK)
        self.assertIn('August 2026', result.text)
        self.assertIn('47,833.33', result.text)
        self.assertIn('tax', result.text)

    def test_no_salary_structure_states_the_real_reason_not_a_generic_empty(self):
        """``has_forecast=False`` is a real, specific state -- HRM's own
        ``reason`` is the answer, not `query_dataset`'s generic 'no data for
        this month' fallback, which would say nothing an employee could act
        on."""
        result, _ = self._run(
            {'dataset': 'my_pay_forecast'}, payload=MY_PAY_FORECAST_NO_STRUCTURE_ENVELOPE,
        )
        self.assertEqual(result.status, Status.OK)
        self.assertIn('no salary structure', result.text)

    def test_group_by_is_refused_for_my_pay_forecast(self):
        result, mocked = self._run({'dataset': 'my_pay_forecast', 'group_by': 'department'})
        self.assertEqual(result.status, Status.INVALID)
        mocked.assert_not_called()

    def test_compare_is_refused_for_my_pay_forecast(self):
        result, mocked = self._run({'dataset': 'my_pay_forecast', 'compare': 'previous_period'})
        self.assertEqual(result.status, Status.INVALID)
        mocked.assert_not_called()


SERIES_ENVELOPE = {
    'data': {
        'granularity': 'week',
        'points': [
            {'bucket': 'Wk 1', 'rate': 80.0, 'present': 16, 'absent': 4},
            {'bucket': 'Wk 2', 'rate': None, 'present': 0, 'absent': 0},
        ],
    },
}

BREAKDOWN_ENVELOPE = {
    'data': {
        'by': 'department',
        'rows': [
            {'key': 'Engineering', 'rate_display': '40.0%', 'absent': 6,
             'unrecorded_days': 1},
            {'key': 'Sales', 'rate_display': '95.0%', 'absent': 0,
             'unrecorded_days': 0},
        ],
    },
}


class SeriesDatasetTests(SimpleTestCase):

    def _run(self, arguments, payload=SERIES_ENVELOPE):
        with mock.patch.object(datasets, 'get', return_value=payload) as mocked:
            return datasets.query_dataset(arguments, a_context()), mocked

    def test_a_series_is_reported_bucket_by_bucket(self):
        result, _ = self._run({'dataset': 'attendance_series'})
        self.assertEqual(result.status, Status.OK)
        self.assertIn('Wk 1', result.text)
        self.assertIn('80%', result.text)

    def test_a_bucket_with_no_rate_says_so_rather_than_zero(self):
        """`None` means no owed days, not a 0% rate -- must not be printed as
        one, the same rule `AttendanceSummaryProvider`'s own totals enforce."""
        result, _ = self._run({'dataset': 'attendance_series'})
        self.assertIn('no rate', result.text)
        self.assertNotIn('0%', result.text.split('Wk 2')[1].split('\n')[0])

    def test_no_points_is_empty_not_a_crash(self):
        result, _ = self._run(
            {'dataset': 'attendance_series'}, payload={'data': {'points': []}},
        )
        self.assertEqual(result.status, Status.EMPTY)


class BreakdownDatasetTests(SimpleTestCase):

    def _run(self, arguments, payload=BREAKDOWN_ENVELOPE):
        with mock.patch.object(datasets, 'get', return_value=payload) as mocked:
            result = datasets.query_dataset(arguments, a_context())
            return result, mocked

    def test_a_breakdown_is_reported_worst_first(self):
        result, _ = self._run(
            {'dataset': 'attendance_breakdown', 'group_by': 'department'}
        )
        self.assertEqual(result.status, Status.OK)
        self.assertIn('Engineering', result.text)
        self.assertIn('40.0%', result.text)

    def test_group_by_reaches_hrm_as_the_by_param(self):
        _, mocked = self._run(
            {'dataset': 'attendance_breakdown', 'group_by': 'location'}
        )
        sent_params = mocked.call_args[0][2]
        self.assertEqual(sent_params['by'], 'location')

    def test_group_by_on_a_dataset_that_does_not_support_it_is_refused(self):
        result, mocked = self._run(
            {'dataset': 'attendance_summary', 'group_by': 'department'}
        )
        self.assertEqual(result.status, Status.INVALID)
        mocked.assert_not_called()

    def test_an_invalid_group_by_is_refused_before_any_call_is_made(self):
        result, mocked = self._run(
            {'dataset': 'attendance_breakdown', 'group_by': 'planet'}
        )
        self.assertEqual(result.status, Status.INVALID)
        mocked.assert_not_called()

    def test_no_group_by_still_works_hrm_defaults_to_department(self):
        result, _ = self._run({'dataset': 'attendance_breakdown'})
        self.assertEqual(result.status, Status.OK)

    def test_no_rows_is_empty_not_a_crash(self):
        result, _ = self._run(
            {'dataset': 'attendance_breakdown'}, payload={'data': {'rows': []}},
        )
        self.assertEqual(result.status, Status.EMPTY)


class CompareSummaryTests(SimpleTestCase):

    CURRENT = ENVELOPE
    PREVIOUS = {
        'data': {
            'totals': {
                'employees': 5, 'present': 15, 'absent': 7, 'late': 2,
                'on_leave': 1, 'working_days': 25, 'rate': 78.0,
                'rate_display': '78.0%', 'coverage': 90.0,
            },
        },
    }

    def _run(self, arguments, current=None, previous=None):
        with mock.patch.object(
            datasets, 'get',
            side_effect=[current or self.CURRENT, previous or self.PREVIOUS],
        ) as mocked:
            result = datasets.query_dataset(arguments, a_context())
            return result, mocked

    def test_two_calls_are_made_current_then_previous(self):
        result, mocked = self._run(
            {'dataset': 'attendance_summary', 'compare': 'previous_period'}
        )
        self.assertEqual(result.status, Status.OK)
        self.assertEqual(mocked.call_count, 2)
        first_range = mocked.call_args_list[0][0][2]
        second_range = mocked.call_args_list[1][0][2]
        self.assertNotEqual(
            (first_range['date_from'], first_range['date_to']),
            (second_range['date_from'], second_range['date_to']),
        )

    def test_the_delta_is_computed_in_python_and_reported(self):
        result, _ = self._run(
            {'dataset': 'attendance_summary', 'compare': 'previous_period'}
        )
        self.assertIn('91.3%', result.text)
        self.assertIn('78.0%', result.text)
        self.assertIn('+13.3', result.text)

    def test_the_delta_is_rounded_to_one_decimal_like_rate_display(self):
        """Live-caught: HRM's raw `rate` floats subtract to things like
        28.153000000000002, which must never reach the reply -- every other
        rate in this tool is shown at HRM's own one-decimal `rate_display`
        precision, and the delta must match it."""
        result, _ = self._run(
            {'dataset': 'attendance_summary', 'compare': 'previous_period'},
            current={'data': {'totals': {
                **ENVELOPE['data']['totals'], 'rate': 91.847592,
            }}},
            previous={'data': {'totals': {
                **self.PREVIOUS['data']['totals'], 'rate': 63.694218,
            }}},
        )
        self.assertIn('+28.1', result.text)
        self.assertNotIn('28.099999', result.text)
        self.assertNotIn('91.847592', result.text)

    def test_an_unsupported_comparison_word_is_refused_before_any_call(self):
        result, mocked = self._run(
            {'dataset': 'attendance_summary', 'compare': 'last_tuesday'}
        )
        self.assertEqual(result.status, Status.INVALID)
        mocked.assert_not_called()

    def test_compare_is_refused_for_the_series_dataset(self):
        result, mocked = self._run(
            {'dataset': 'attendance_series', 'compare': 'previous_period'}
        )
        self.assertEqual(result.status, Status.INVALID)
        mocked.assert_not_called()

    def test_same_period_last_year_is_also_accepted(self):
        result, _ = self._run(
            {'dataset': 'attendance_summary', 'compare': 'same_period_last_year'}
        )
        self.assertEqual(result.status, Status.OK)

    def test_a_failure_on_the_second_call_is_reported_as_unavailable(self):
        with mock.patch.object(
            datasets, 'get', side_effect=[self.CURRENT, Exception('down')],
        ):
            result = datasets.query_dataset(
                {'dataset': 'attendance_summary', 'compare': 'previous_period'},
                a_context(),
            )
        self.assertEqual(result.status, Status.UNAVAILABLE)

    def test_no_previous_totals_is_empty_not_a_crash(self):
        result, _ = self._run(
            {'dataset': 'attendance_summary', 'compare': 'previous_period'},
            previous={'data': {}},
        )
        self.assertEqual(result.status, Status.EMPTY)


class CompareBreakdownTests(SimpleTestCase):

    CURRENT = {
        'data': {
            'by': 'department',
            'rows': [
                {'key': 'Engineering', 'rate': 40.0, 'rate_display': '40.0%'},
                {'key': 'Sales', 'rate': 95.0, 'rate_display': '95.0%'},
                {'key': 'New Team', 'rate': 50.0, 'rate_display': '50.0%'},
            ],
        },
    }
    PREVIOUS = {
        'data': {
            'by': 'department',
            'rows': [
                {'key': 'Engineering', 'rate': 70.0, 'rate_display': '70.0%'},
                {'key': 'Sales', 'rate': 90.0, 'rate_display': '90.0%'},
            ],
        },
    }

    def _run(self, arguments):
        with mock.patch.object(
            datasets, 'get', side_effect=[self.CURRENT, self.PREVIOUS],
        ) as mocked:
            return datasets.query_dataset(arguments, a_context()), mocked

    def test_the_worst_decline_is_named_first(self):
        result, _ = self._run({
            'dataset': 'attendance_breakdown', 'group_by': 'department',
            'compare': 'previous_period',
        })
        self.assertEqual(result.status, Status.OK)
        lines = [line for line in result.text.splitlines() if line.startswith('-')]
        self.assertTrue(lines[0].startswith('- Engineering'))

    def test_a_department_with_no_prior_figure_is_not_reported_as_the_worst(self):
        """The exact failure `agent.evidence.compute.rank_declines` exists to
        prevent, exercised through the tool that actually calls it."""
        result, _ = self._run({
            'dataset': 'attendance_breakdown', 'compare': 'previous_period',
        })
        lines = [line for line in result.text.splitlines() if line.startswith('-')]
        self.assertNotEqual(lines[0].split(':')[0], '- New Team')
        self.assertIn('New Team', result.text)
        self.assertIn('no prior figure', result.text)


WORKFORCE_SUMMARY_ENVELOPE = {
    'data': {
        'headcount': {'employed': 120, 'departed': 8, 'total_on_file': 128},
        'movement': {'joiners': 5, 'leavers': 2, 'net': 3},
    },
}

WORKFORCE_BREAKDOWN_ENVELOPE = {
    'data': {
        'by': 'department',
        'rows': [
            {'key': 'Engineering', 'value': 40},
            {'key': 'Sales', 'value': 30},
        ],
        'total': 70,
    },
}

HEADCOUNT_SERIES_ENVELOPE = {
    'data': {
        'granularity': 'month',
        'points': [
            {'bucket': 'Jan', 'headcount': 100, 'joiners': 5, 'leavers': 2, 'net': 3},
            {'bucket': 'Feb', 'headcount': 103, 'joiners': 4, 'leavers': 1, 'net': 3},
        ],
    },
}


class WorkforceDatasetTests(SimpleTestCase):

    def _run(self, arguments, payload):
        with mock.patch.object(datasets, 'get', return_value=payload) as mocked:
            return datasets.query_dataset(arguments, a_context()), mocked

    def test_workforce_summary_is_reported(self):
        result, _ = self._run(
            {'dataset': 'workforce_summary'}, WORKFORCE_SUMMARY_ENVELOPE,
        )
        self.assertEqual(result.status, Status.OK)
        self.assertIn('120', result.text)
        self.assertIn('5 joined', result.text)

    def test_no_headcount_is_empty_not_a_crash(self):
        result, _ = self._run(
            {'dataset': 'workforce_summary'}, {'data': {}},
        )
        self.assertEqual(result.status, Status.EMPTY)

    def test_workforce_breakdown_is_reported(self):
        result, _ = self._run(
            {'dataset': 'workforce_breakdown', 'group_by': 'department'},
            WORKFORCE_BREAKDOWN_ENVELOPE,
        )
        self.assertEqual(result.status, Status.OK)
        self.assertIn('Engineering: 40', result.text)

    def test_workforce_breakdown_accepts_derived_dimensions(self):
        result, mocked = self._run(
            {'dataset': 'workforce_breakdown', 'group_by': 'gender'},
            WORKFORCE_BREAKDOWN_ENVELOPE,
        )
        self.assertEqual(result.status, Status.OK)
        self.assertEqual(mocked.call_args[0][2]['by'], 'gender')

    def test_a_group_by_choice_valid_for_attendance_is_invalid_for_workforce(self):
        """`department`/`location` are valid for both, but the reverse is
        not true -- `gender` means nothing to `AttendanceBreakdownProvider`,
        and the tool must say so before making a call HRM would 400 on."""
        result, mocked = self._run(
            {'dataset': 'attendance_breakdown', 'group_by': 'gender'}, {},
        )
        self.assertEqual(result.status, Status.INVALID)
        mocked.assert_not_called()

    def test_group_by_on_a_dataset_with_no_dimension_is_refused(self):
        result, mocked = self._run(
            {'dataset': 'workforce_summary', 'group_by': 'department'}, {},
        )
        self.assertEqual(result.status, Status.INVALID)
        mocked.assert_not_called()

    def test_headcount_series_is_reported(self):
        result, _ = self._run(
            {'dataset': 'headcount_series'}, HEADCOUNT_SERIES_ENVELOPE,
        )
        self.assertEqual(result.status, Status.OK)
        self.assertIn('Jan', result.text)
        self.assertIn('100 headcount', result.text)

    def test_compare_is_refused_for_headcount_series(self):
        result, mocked = self._run(
            {'dataset': 'headcount_series', 'compare': 'previous_period'}, {},
        )
        self.assertEqual(result.status, Status.INVALID)
        mocked.assert_not_called()


class WorkforceCompareTests(SimpleTestCase):

    def _run(self, arguments, current, previous):
        with mock.patch.object(
            datasets, 'get', side_effect=[current, previous],
        ) as mocked:
            return datasets.query_dataset(arguments, a_context()), mocked

    def test_workforce_summary_compare_reports_the_delta(self):
        previous = {
            'data': {
                'headcount': {'employed': 110, 'departed': 5},
                'movement': {'joiners': 3, 'leavers': 4, 'net': -1},
            },
        }
        result, _ = self._run(
            {'dataset': 'workforce_summary', 'compare': 'previous_period'},
            WORKFORCE_SUMMARY_ENVELOPE, previous,
        )
        self.assertEqual(result.status, Status.OK)
        self.assertIn('120', result.text)
        self.assertIn('110', result.text)
        self.assertIn('+10', result.text)

    def test_workforce_breakdown_compare_ranks_the_biggest_decline_first(self):
        current = {
            'data': {'by': 'department', 'rows': [
                {'key': 'Engineering', 'value': 20},
                {'key': 'Sales', 'value': 35},
            ]},
        }
        previous = {
            'data': {'by': 'department', 'rows': [
                {'key': 'Engineering', 'value': 40},
                {'key': 'Sales', 'value': 30},
            ]},
        }
        result, _ = self._run(
            {'dataset': 'workforce_breakdown', 'compare': 'previous_period'},
            current, previous,
        )
        self.assertEqual(result.status, Status.OK)
        lines = [line for line in result.text.splitlines() if line.startswith('-')]
        self.assertTrue(lines[0].startswith('- Engineering'))


LEAVE_SUMMARY_ENVELOPE = {
    'data': {
        'as_of': '2026-09-28',
        'on_leave_today': 2,
        'pending_requests': 1,
        'absent_today_count': 3,
        'pending_people': [
            {'name': 'Rahim', 'department': 'Engineering',
             'from': '2026-10-01', 'to': '2026-10-03', 'starts_in_days': 3},
        ],
    },
}


class LeaveSummaryDatasetTests(SimpleTestCase):
    """`hr.leave_summary` is a snapshot, not a period dataset -- no
    `group_by`, no `compare` -- and its `pending_people` rows have already
    had write-affordance fields stripped by HRM before this tool ever sees
    them (see `LeaveSummaryProvider.ai_strip`, HRM repo)."""

    def _run(self, arguments, payload=LEAVE_SUMMARY_ENVELOPE):
        with mock.patch.object(datasets, 'get', return_value=payload) as mocked:
            return datasets.query_dataset(arguments, a_context()), mocked

    def test_leave_summary_is_reported(self):
        result, _ = self._run({'dataset': 'leave_summary'})
        self.assertEqual(result.status, Status.OK)
        self.assertIn('2 on approved leave', result.text)
        self.assertIn('1 pending requests', result.text)
        self.assertIn('3 absent', result.text)
        self.assertIn('Rahim', result.text)

    def test_no_data_is_reported_as_empty_not_a_crash(self):
        result, _ = self._run({'dataset': 'leave_summary'}, payload={'data': {}})
        self.assertEqual(result.status, Status.EMPTY)

    def test_group_by_is_refused_leave_summary_has_no_dimension(self):
        result, mocked = self._run(
            {'dataset': 'leave_summary', 'group_by': 'department'},
        )
        self.assertEqual(result.status, Status.INVALID)
        mocked.assert_not_called()

    def test_compare_is_refused_leave_summary_is_a_snapshot(self):
        result, mocked = self._run(
            {'dataset': 'leave_summary', 'compare': 'previous_period'},
        )
        self.assertEqual(result.status, Status.INVALID)
        mocked.assert_not_called()

    def test_stripped_fields_never_reach_the_result_data(self):
        """This tool only relays what HRM sends -- proving `can_act` etc.
        are absent here would only prove the mock fixture omits them, not
        that anything strips them. The real contract (`ai_strip` actually
        redacting the live payload) is HRM's own test,
        `tests/ai_access_test_cases/test_views.py::LeaveDatasetTests`."""
        result, _ = self._run({'dataset': 'leave_summary'})
        row = result.data['pending_people'][0]
        self.assertNotIn('can_act', row)
        self.assertNotIn('approval_id', row)
        self.assertNotIn('actions', row)


PAYROLL_SUMMARY_ENVELOPE = {
    'data': {
        'company': {'id': 4, 'name': 'Tanvir Constructions Ltd'},
        'period': {'id': 12, 'name': 'June 2026', 'status': 'PAID'},
        'periods_exist': True,
        'totals': {
            'employees': 5, 'gross': '250000.00', 'deductions': '15000.00',
            'net': '235000.00', 'allowances': '5000.00', 'overtime': '2000.00',
            'bonuses': '0.00',
        },
        'disbursement': {
            'paid_count': 4, 'paid_amount': '188000.00', 'unpaid_count': 1,
            'unpaid_amount': '47000.00', 'rate': 80.0,
        },
        'coverage': {'expected': 5, 'with_record': 5, 'missing': 0, 'sample': []},
    },
}

NEEDS_COMPANY_ENVELOPE = {
    'data': {'needs_company': True, 'company_count': 2,
              'reason': 'Pick a company.'},
}


class PayrollSummaryDatasetTests(SimpleTestCase):
    """`payroll.summary` is one pay period, not a date range -- no
    `group_by`, no `compare` -- and a caller with more than one company in
    scope gets `needs_company` instead of a cross-company total
    (`PayrollProvider.resolve_company`, HRM repo)."""

    def _run(self, arguments, payload=PAYROLL_SUMMARY_ENVELOPE):
        with mock.patch.object(datasets, 'get', return_value=payload) as mocked:
            return datasets.query_dataset(arguments, a_context()), mocked

    def test_payroll_summary_is_reported(self):
        result, _ = self._run({'dataset': 'payroll_summary'})
        self.assertEqual(result.status, Status.OK)
        self.assertIn('235,000.00', result.text)
        self.assertIn('5 employees', result.text)
        self.assertIn('4 paid', result.text)
        self.assertIn('1 unpaid', result.text)

    def test_needs_company_is_reported_as_empty_not_a_total(self):
        result, mocked = self._run(
            {'dataset': 'payroll_summary'}, payload=NEEDS_COMPANY_ENVELOPE,
        )
        self.assertEqual(result.status, Status.EMPTY)
        self.assertIn('2', result.text)
        mocked.assert_called_once()

    def test_no_periods_is_reported_as_empty_not_a_crash(self):
        result, _ = self._run(
            {'dataset': 'payroll_summary'},
            payload={'data': {
                'company': {'id': 4, 'name': 'Tanvir Constructions Ltd'},
                'period': None, 'periods_exist': False,
            }},
        )
        self.assertEqual(result.status, Status.EMPTY)

    def test_group_by_is_refused_payroll_summary_has_no_dimension(self):
        result, mocked = self._run(
            {'dataset': 'payroll_summary', 'group_by': 'department'},
        )
        self.assertEqual(result.status, Status.INVALID)
        mocked.assert_not_called()

    def test_compare_is_refused_payroll_summary_is_one_period(self):
        result, mocked = self._run(
            {'dataset': 'payroll_summary', 'compare': 'previous_period'},
        )
        self.assertEqual(result.status, Status.INVALID)
        mocked.assert_not_called()


PAYROLL_PERIODS_ENVELOPE = {
    'data': {
        'company': {'id': 4, 'name': 'Tanvir Constructions Ltd'},
        'periods_exist': True,
        'selected_period_id': 12,
        'periods': [
            {'id': 11, 'name': 'May 2026', 'employees': 5, 'gross': '240000.00',
             'deductions': '14000.00', 'net': '226000.00', 'paid_count': 5,
             'paid_amount': '226000.00', 'disbursement_rate': 100.0,
             'is_selected': False},
            {'id': 12, 'name': 'June 2026', 'employees': 5, 'gross': '250000.00',
             'deductions': '15000.00', 'net': '235000.00', 'paid_count': 4,
             'paid_amount': '188000.00', 'disbursement_rate': 80.0,
             'is_selected': True},
        ],
        'basis': 'Totals over the records this user may see, not the run totals.',
    },
}


class PayrollPeriodsDatasetTests(SimpleTestCase):
    """`payroll_periods` is a trend, not a snapshot -- 12 periods, oldest
    first, no `group_by`/`compare` (matches `payroll_summary`'s precedent,
    absent from `_GROUP_BY_CHOICES`/`_COMPARE_FORMATTERS`)."""

    def _run(self, arguments, payload=PAYROLL_PERIODS_ENVELOPE):
        with mock.patch.object(datasets, 'get', return_value=payload) as mocked:
            return datasets.query_dataset(arguments, a_context()), mocked

    def test_payroll_periods_is_reported_oldest_first(self):
        result, _ = self._run({'dataset': 'payroll_periods'})
        self.assertEqual(result.status, Status.OK)
        lines = [line for line in result.text.splitlines() if line.startswith('-')]
        self.assertTrue(lines[0].startswith('- May 2026'))
        self.assertTrue(lines[1].startswith('- June 2026'))
        self.assertIn('235,000.00', result.text)
        self.assertIn('80% disbursed', result.text)

    def _dated(self):
        rows = [
            {'name': 'June 2026', 'start_date': '2026-06-01', 'end_date': '2026-06-30',
             'employees': 5, 'net': '1226000.00', 'disbursement_rate': 100.0},
            {'name': 'July 2026', 'start_date': '2026-07-01', 'end_date': '2026-07-31',
             'employees': 5, 'net': '235000.00', 'disbursement_rate': 80.0},
            {'name': 'August 2026', 'start_date': '2026-08-01', 'end_date': '2026-08-31',
             'employees': 6, 'net': '240000.00', 'disbursement_rate': 50.0},
        ]
        return {'data': {**PAYROLL_PERIODS_ENVELOPE['data'], 'periods': rows}}

    def _on(self, today, arguments):
        class Today(datasets.date):
            @classmethod
            def today(cls):
                return today
        with mock.patch.object(datasets, 'date', Today):
            return self._run(arguments, payload=self._dated())[0]

    def test_money_is_printed_with_thousands_separators(self):
        result, _ = self._run({'dataset': 'payroll_periods'}, payload=self._dated())
        self.assertIn('1,226,000.00 net', result.text)
        self.assertNotIn('1226000.00', result.text)

    def test_no_period_named_lists_every_period(self):
        result = self._on(datasets.date(2026, 8, 15), {'dataset': 'payroll_periods'})
        self.assertEqual(result.text.count('\n- '), 3)

    def test_a_named_quarter_lists_only_its_pay_periods(self):
        result = self._on(datasets.date(2026, 8, 15),
                          {'dataset': 'payroll_periods', 'period': 'this_quarter'})
        self.assertIn('Q3 2026', result.text)
        self.assertIn('2 pay period(s)', result.text)
        self.assertNotIn('June 2026', result.text)
        self.assertEqual(len(result.data['periods']), 2)

    def test_a_quarter_with_no_pay_period_says_so_and_names_the_latest(self):
        result = self._on(datasets.date(2026, 10, 1),
                          {'dataset': 'payroll_periods', 'period': 'this_quarter'})
        self.assertEqual(result.status, Status.OK)
        self.assertIn('No pay period', result.text)
        self.assertIn('August 2026', result.text)
        self.assertNotIn('\n- ', result.text)

    def test_a_span_older_than_the_twelve_kept_says_it_is_cut_short(self):
        result = self._on(datasets.date(2026, 8, 15),
                          {'dataset': 'payroll_periods', 'period': 'this_year'})
        self.assertIn('Only the last 12 pay periods', result.text)

    def test_narrowing_does_not_change_the_stored_payload(self):
        payload = self._dated()
        with mock.patch.object(datasets, 'get', return_value=payload):
            datasets.query_dataset(
                {'dataset': 'payroll_periods', 'period': 'last_month'}, a_context())
        self.assertEqual(len(payload['data']['periods']), 3)

    def test_needs_company_is_reported_as_empty_not_a_total(self):
        result, mocked = self._run(
            {'dataset': 'payroll_periods'}, payload=NEEDS_COMPANY_ENVELOPE,
        )
        self.assertEqual(result.status, Status.EMPTY)
        mocked.assert_called_once()

    def test_no_periods_is_reported_as_empty_not_a_crash(self):
        result, _ = self._run(
            {'dataset': 'payroll_periods'},
            payload={'data': {
                'company': {'id': 4, 'name': 'Tanvir Constructions Ltd'},
                'periods': [], 'periods_exist': False,
            }},
        )
        self.assertEqual(result.status, Status.EMPTY)

    def test_group_by_is_refused_payroll_periods_has_no_dimension(self):
        result, mocked = self._run(
            {'dataset': 'payroll_periods', 'group_by': 'department'},
        )
        self.assertEqual(result.status, Status.INVALID)
        mocked.assert_not_called()

    def test_compare_is_refused_payroll_periods_is_already_a_trend(self):
        result, mocked = self._run(
            {'dataset': 'payroll_periods', 'compare': 'previous_period'},
        )
        self.assertEqual(result.status, Status.INVALID)
        mocked.assert_not_called()


PAYROLL_DEDUCTIONS_ENVELOPE = {
    'data': {
        'company': {'id': 4, 'name': 'Tanvir Constructions Ltd'},
        'period': {'id': 12, 'name': 'June 2026'},
        'periods_exist': True,
        'total_deductions': '15000.00',
        'total_earnings': '250000.00',
        'families': [
            {'family': 'attendance_deductions', 'label': 'Attendance',
             'total': '1000.00', 'items': [{'label': 'Absent', 'value': '1000.00'}]},
            {'family': 'regular_deductions', 'label': 'Regular',
             'total': '9000.00', 'items': [{'label': 'Provident Fund', 'value': '9000.00'}]},
            {'family': 'tax_deductions', 'label': 'Tax',
             'total': '5000.00', 'items': [{'label': 'Income Tax', 'value': '5000.00'}]},
        ],
        'earnings': [
            {'label': 'Base salary', 'value': '245000.00'},
            {'label': 'Allowances', 'value': '5000.00'},
            {'label': 'Overtime', 'value': '0.00'},
            {'label': 'Bonuses', 'value': '0.00'},
        ],
        'by_department': [],
        'ordering_note': 'Families are listed in the order payroll applies them.',
    },
}


class PayrollDeductionsDatasetTests(SimpleTestCase):
    """`payroll_deductions` is a snapshot, family by family, in waterfall
    order -- not sorted by size -- no `group_by`/`compare` (matches
    `payroll_summary`'s precedent, absent from
    `_GROUP_BY_CHOICES`/`_COMPARE_FORMATTERS`)."""

    def _run(self, arguments, payload=PAYROLL_DEDUCTIONS_ENVELOPE):
        with mock.patch.object(datasets, 'get', return_value=payload) as mocked:
            return datasets.query_dataset(arguments, a_context()), mocked

    def test_payroll_deductions_is_reported_in_waterfall_order(self):
        result, _ = self._run({'dataset': 'payroll_deductions'})
        self.assertEqual(result.status, Status.OK)
        lines = [line for line in result.text.splitlines() if line.startswith('-')]
        self.assertTrue(lines[0].startswith('- Attendance'))
        self.assertTrue(lines[1].startswith('- Regular'))
        self.assertTrue(lines[2].startswith('- Tax'))
        self.assertIn('15,000.00', result.text)
        self.assertIn('250,000.00', result.text)

    def test_needs_company_is_reported_as_empty_not_a_total(self):
        result, mocked = self._run(
            {'dataset': 'payroll_deductions'}, payload=NEEDS_COMPANY_ENVELOPE,
        )
        self.assertEqual(result.status, Status.EMPTY)
        mocked.assert_called_once()

    def test_no_periods_is_reported_as_empty_not_a_crash(self):
        result, _ = self._run(
            {'dataset': 'payroll_deductions'},
            payload={'data': {
                'company': {'id': 4, 'name': 'Tanvir Constructions Ltd'},
                'period': None, 'periods_exist': False, 'families': [], 'earnings': [],
            }},
        )
        self.assertEqual(result.status, Status.EMPTY)

    def test_no_families_is_reported_as_empty_not_a_crash(self):
        result, _ = self._run(
            {'dataset': 'payroll_deductions'},
            payload={'data': {
                'company': {'id': 4, 'name': 'Tanvir Constructions Ltd'},
                'period': {'id': 12, 'name': 'June 2026'},
                'periods_exist': True, 'families': [], 'earnings': [],
            }},
        )
        self.assertEqual(result.status, Status.EMPTY)

    def test_group_by_is_refused_payroll_deductions_has_no_dimension(self):
        result, mocked = self._run(
            {'dataset': 'payroll_deductions', 'group_by': 'department'},
        )
        self.assertEqual(result.status, Status.INVALID)
        mocked.assert_not_called()

    def test_compare_is_refused_payroll_deductions_is_a_snapshot(self):
        result, mocked = self._run(
            {'dataset': 'payroll_deductions', 'compare': 'previous_period'},
        )
        self.assertEqual(result.status, Status.INVALID)
        mocked.assert_not_called()


PAYROLL_EXCEPTIONS_ENVELOPE = {
    'data': {
        'company': {'id': 4, 'name': 'Tanvir Constructions Ltd'},
        'period': {'id': 12, 'name': 'June 2026'},
        'total': 2,
        'groups': [
            {'key': 'failed_vouchers', 'label': 'Payroll postings ERP rejected',
             'severity': 'danger', 'count': 1, 'why': 'Silent failure.',
             'rows': [{'id': 1, 'title': 'Payroll Accrual', 'subtitle': '42',
                       'amount': '1000.00', 'attempts': 1,
                       'note': 'Salary payable account is not set.', 'at': None}]},
            {'key': 'zero_take_home', 'label': 'Nothing to take home',
             'severity': 'warning', 'count': 1, 'why': 'Deductions consumed it all.',
             'rows': [{'id': 7, 'title': 'Jamie Rivera', 'subtitle': 'EMP-007',
                       'amount': '50000.00', 'note': '50000.00 deducted'}]},
        ],
    },
}


class PayrollExceptionsDatasetTests(SimpleTestCase):
    """`payroll_exceptions` is a snapshot, worst issue first -- no
    `group_by`/`compare` (matches `payroll_summary`'s precedent, absent from
    `_GROUP_BY_CHOICES`/`_COMPARE_FORMATTERS`)."""

    def _run(self, arguments, payload=PAYROLL_EXCEPTIONS_ENVELOPE):
        with mock.patch.object(datasets, 'get', return_value=payload) as mocked:
            return datasets.query_dataset(arguments, a_context()), mocked

    def test_payroll_exceptions_is_reported_worst_first(self):
        result, _ = self._run({'dataset': 'payroll_exceptions'})
        self.assertEqual(result.status, Status.OK)
        lines = [line for line in result.text.splitlines() if line.startswith('-')]
        self.assertTrue(lines[0].startswith('- Payroll postings ERP rejected'))
        self.assertTrue(lines[1].startswith('- Nothing to take home'))
        self.assertIn('Payroll Accrual', result.text)
        self.assertIn('2 issue(s)', result.text)

    def test_needs_company_is_reported_as_empty_not_a_total(self):
        result, mocked = self._run(
            {'dataset': 'payroll_exceptions'}, payload=NEEDS_COMPANY_ENVELOPE,
        )
        self.assertEqual(result.status, Status.EMPTY)
        mocked.assert_called_once()

    def test_no_groups_is_reported_as_empty_not_a_crash(self):
        result, _ = self._run(
            {'dataset': 'payroll_exceptions'},
            payload={'data': {
                'company': {'id': 4, 'name': 'Tanvir Constructions Ltd'},
                'period': {'id': 12, 'name': 'June 2026'},
                'total': 0, 'groups': [],
            }},
        )
        self.assertEqual(result.status, Status.EMPTY)

    def test_group_by_is_refused_payroll_exceptions_has_no_dimension(self):
        result, mocked = self._run(
            {'dataset': 'payroll_exceptions', 'group_by': 'department'},
        )
        self.assertEqual(result.status, Status.INVALID)
        mocked.assert_not_called()

    def test_compare_is_refused_payroll_exceptions_is_a_snapshot(self):
        result, mocked = self._run(
            {'dataset': 'payroll_exceptions', 'compare': 'previous_period'},
        )
        self.assertEqual(result.status, Status.INVALID)
        mocked.assert_not_called()


PAYROLL_FORECAST_ENVELOPE = {
    'data': {
        'company': {'id': 4, 'name': 'Tanvir Constructions Ltd'},
        'base_period': {'id': 11, 'name': 'June 2026'},
        'next_period': {'id': 12, 'name': 'July 2026'},
        'base': {'employees': 5, 'gross': '250000.00', 'deductions': '15000.00',
                 'net': '235000.00'},
        'adjustments': [
            {'key': 'joiners', 'label': 'Joiners since the base period',
             'count': 1, 'amount': '20000.00', 'direction': 'up', 'basis': ''},
            {'key': 'leavers', 'label': 'Leavers since the base period',
             'count': 0, 'amount': '0.00', 'direction': 'down', 'basis': ''},
            {'key': 'increments', 'label': 'Approved increments taking effect',
             'count': 0, 'amount': '0.00', 'direction': 'up', 'basis': ''},
        ],
        'estimate': {'gross': '270000.00', 'change': '20000.00',
                     'change_percent': 8.0, 'label': 'Estimated'},
        'committed_recovery': {'period': 'July 2026', 'loans': '3000.00',
                                'advances': '1000.00', 'total': '4000.00', 'basis': ''},
        'not_modelled': [
            'Attendance-driven deductions, which need attendance that has not '
            'been recorded yet.',
            'Bonuses and overtime, which are approved per period rather than standing.',
            'Tax slab changes and new statutory deductions.',
        ],
    },
}


class PayrollForecastDatasetTests(SimpleTestCase):
    """`payroll_forecast` is an estimate, not a period range -- no
    `group_by`/`compare` (matches `payroll_summary`'s precedent, absent from
    `_GROUP_BY_CHOICES`/`_COMPARE_FORMATTERS`). Its disclosure of what is
    not modelled must always accompany the number."""

    def _run(self, arguments, payload=PAYROLL_FORECAST_ENVELOPE):
        with mock.patch.object(datasets, 'get', return_value=payload) as mocked:
            return datasets.query_dataset(arguments, a_context()), mocked

    def test_payroll_forecast_is_reported_with_its_disclosure(self):
        result, _ = self._run({'dataset': 'payroll_forecast'})
        self.assertEqual(result.status, Status.OK)
        self.assertIn('270,000.00', result.text)
        self.assertIn('20,000.00', result.text)
        self.assertIn('8.0%', result.text)
        self.assertIn('4,000.00', result.text)
        self.assertIn('Not modelled:', result.text)
        self.assertIn('Attendance-driven deductions', result.text)

    def test_needs_company_is_reported_as_empty_not_an_estimate(self):
        result, mocked = self._run(
            {'dataset': 'payroll_forecast'}, payload=NEEDS_COMPANY_ENVELOPE,
        )
        self.assertEqual(result.status, Status.EMPTY)
        mocked.assert_called_once()

    def test_no_base_period_is_reported_as_empty_not_a_crash(self):
        result, _ = self._run(
            {'dataset': 'payroll_forecast'},
            payload={'data': {
                'company': {'id': 4, 'name': 'Tanvir Constructions Ltd'},
                'base_period': None, 'next_period': None, 'estimate': None,
                'reason': 'No finalised, approved or paid period to forecast from.',
                'not_modelled': [],
            }},
        )
        self.assertEqual(result.status, Status.EMPTY)

    def test_group_by_is_refused_payroll_forecast_has_no_dimension(self):
        result, mocked = self._run(
            {'dataset': 'payroll_forecast', 'group_by': 'department'},
        )
        self.assertEqual(result.status, Status.INVALID)
        mocked.assert_not_called()

    def test_compare_is_refused_payroll_forecast_is_an_estimate(self):
        result, mocked = self._run(
            {'dataset': 'payroll_forecast', 'compare': 'previous_period'},
        )
        self.assertEqual(result.status, Status.INVALID)
        mocked.assert_not_called()


PAYROLL_COMPARISON_ENVELOPE = {
    'data': {
        'company': {'id': 4, 'name': 'Tanvir Constructions Ltd'},
        'periods_exist': True,
        'same_period': False,
        'baseline': {'id': 12, 'name': 'June 2026'},
        'comparison': {'id': 11, 'name': 'May 2026'},
        'movement': {
            'components': [],
            'employees': {'value': 5, 'compare_value': 4, 'change': 1, 'direction': 'up'},
            'net': {'value': '235000.00', 'compare_value': '200000.00',
                    'change': '35000.00', 'compare_percent': None,
                    'change_percent': 17.5, 'direction': 'up'},
            'gross': {'value': '250000.00', 'compare_value': '210000.00',
                      'change': '40000.00', 'change_percent': 19.0, 'direction': 'up'},
            'cost_per_employee': {},
        },
        'deductions': [],
        'people': {},
        'by_department': [],
        'reconciliation': {
            'net_change': '35000.00', 'explained': '35000.00',
            'gross_movement': '45000.00',
            'parts': [
                {'key': 'joined', 'label': 'Paid this period only',
                 'amount': '40000.00', 'count': 1},
                {'key': 'left', 'label': 'Paid last period only',
                 'amount': '0.00', 'count': 0},
                {'key': 'changed', 'label': 'Pay changed',
                 'amount': '-5000.00', 'count': 1},
            ],
            'residual': '0.00',
        },
        'basis': 'Both sides totalled over the records you may see.',
    },
}


class PayrollComparisonDatasetTests(SimpleTestCase):
    """`payroll_comparison` always compares the current period against the
    previous one payroll ran -- no `group_by`/`compare` (it already IS a
    fixed comparison; absent from `_GROUP_BY_CHOICES`/`_COMPARE_FORMATTERS`
    like every other payroll snapshot)."""

    def _run(self, arguments, payload=PAYROLL_COMPARISON_ENVELOPE):
        with mock.patch.object(datasets, 'get', return_value=payload) as mocked:
            return datasets.query_dataset(arguments, a_context()), mocked

    def test_payroll_comparison_is_reported(self):
        result, _ = self._run({'dataset': 'payroll_comparison'})
        self.assertEqual(result.status, Status.OK)
        self.assertIn('June 2026', result.text)
        self.assertIn('May 2026', result.text)
        self.assertIn('35,000.00', result.text)
        self.assertIn('Pay changed', result.text)

    def test_a_residual_is_named_when_present(self):
        payload = copy.deepcopy(PAYROLL_COMPARISON_ENVELOPE)
        payload['data']['reconciliation']['residual'] = '150.00'
        result, _ = self._run({'dataset': 'payroll_comparison'}, payload=payload)
        self.assertIn('Residual: 150.00', result.text)

    def test_needs_company_is_reported_as_empty_not_a_comparison(self):
        result, mocked = self._run(
            {'dataset': 'payroll_comparison'}, payload=NEEDS_COMPANY_ENVELOPE,
        )
        self.assertEqual(result.status, Status.EMPTY)
        mocked.assert_called_once()

    def test_no_earlier_period_is_reported_as_empty_not_a_crash(self):
        result, _ = self._run(
            {'dataset': 'payroll_comparison'},
            payload={'data': {
                'company': {'id': 4, 'name': 'Tanvir Constructions Ltd'},
                'periods_exist': True,
                'baseline': {'id': 12, 'name': 'June 2026'},
                'comparison': None,
                'reason': 'There is no earlier period with payroll in it to compare against.',
            }},
        )
        self.assertEqual(result.status, Status.EMPTY)

    def test_no_periods_at_all_is_reported_as_empty_not_a_crash(self):
        result, _ = self._run(
            {'dataset': 'payroll_comparison'},
            payload={'data': {
                'company': {'id': 4, 'name': 'Tanvir Constructions Ltd'},
                'periods_exist': False, 'baseline': None, 'comparison': None,
            }},
        )
        self.assertEqual(result.status, Status.EMPTY)

    def test_group_by_is_refused_payroll_comparison_has_no_dimension(self):
        result, mocked = self._run(
            {'dataset': 'payroll_comparison', 'group_by': 'department'},
        )
        self.assertEqual(result.status, Status.INVALID)
        mocked.assert_not_called()

    def test_compare_is_refused_payroll_comparison_already_is_one(self):
        result, mocked = self._run(
            {'dataset': 'payroll_comparison', 'compare': 'previous_period'},
        )
        self.assertEqual(result.status, Status.INVALID)
        mocked.assert_not_called()


PAYROLL_DISBURSEMENT_ENVELOPE = {
    'data': {
        'company': {'id': 4, 'name': 'Tanvir Constructions Ltd'},
        'period': {'id': 12, 'name': 'June 2026'},
        'periods_exist': True,
        'totals': {
            'employees': 5, 'paid_count': 4, 'unpaid_count': 1,
            'net': '235000.00', 'paid_amount': '188000.00',
            'outstanding': '47000.00', 'rate': 80.0, 'runs_awaiting': 1,
        },
        'runs': [
            {'id': 1, 'name': 'Run 1', 'status': 'APPROVED', 'employees': 5,
             'paid_count': 4, 'unpaid_count': 1, 'net': '235000.00',
             'paid_amount': '188000.00', 'outstanding': '47000.00', 'rate': 80.0,
             'is_disbursable': True, 'has_outstanding': True, 'voucher': None,
             'deep_link': '/payroll/payroll-run-management?id=1'},
        ],
        'unpaid_people': {
            'count': 1, 'total': '47000.00',
            'rows': [{'id': 9, 'employee_id': 'EMP-009', 'name': 'Md. Sumon',
                      'department': 'Finance', 'run': 'Run 1', 'amount': '47000.00'}],
            'truncated': 0,
        },
        'methods': [{'method': 'bank_transfer', 'label': 'Bank Transfer',
                     'count': 4, 'amount': '188000.00'}],
        'basis': 'Counted from the payroll records you may see.',
    },
}


class PayrollDisbursementDatasetTests(SimpleTestCase):
    """`payroll_disbursement` is a snapshot -- no `group_by`/`compare`
    (matches `payroll_summary`'s precedent, absent from
    `_GROUP_BY_CHOICES`/`_COMPARE_FORMATTERS`)."""

    def _run(self, arguments, payload=PAYROLL_DISBURSEMENT_ENVELOPE):
        with mock.patch.object(datasets, 'get', return_value=payload) as mocked:
            return datasets.query_dataset(arguments, a_context()), mocked

    def test_payroll_disbursement_is_reported(self):
        result, _ = self._run({'dataset': 'payroll_disbursement'})
        self.assertEqual(result.status, Status.OK)
        self.assertIn('80%', result.text)
        self.assertIn('47,000.00', result.text)
        self.assertIn('Run 1', result.text)
        self.assertIn('Md. Sumon', result.text)
        self.assertIn('Bank Transfer', result.text)

    def test_needs_company_is_reported_as_empty_not_a_total(self):
        result, mocked = self._run(
            {'dataset': 'payroll_disbursement'}, payload=NEEDS_COMPANY_ENVELOPE,
        )
        self.assertEqual(result.status, Status.EMPTY)
        mocked.assert_called_once()

    def test_no_periods_is_reported_as_empty_not_a_crash(self):
        result, _ = self._run(
            {'dataset': 'payroll_disbursement'},
            payload={'data': {
                'company': {'id': 4, 'name': 'Tanvir Constructions Ltd'},
                'period': None, 'periods_exist': False, 'runs': [],
            }},
        )
        self.assertEqual(result.status, Status.EMPTY)

    def test_more_than_the_awaiting_limit_is_summarised_not_dumped(self):
        payload = copy.deepcopy(PAYROLL_DISBURSEMENT_ENVELOPE)
        payload['data']['runs'] = [
            {**payload['data']['runs'][0], 'id': i, 'name': f'Run {i}'}
            for i in range(1, 15)
        ]
        result, _ = self._run({'dataset': 'payroll_disbursement'}, payload=payload)
        self.assertIn('more run(s)', result.text)

    def test_group_by_is_refused_payroll_disbursement_has_no_dimension(self):
        result, mocked = self._run(
            {'dataset': 'payroll_disbursement', 'group_by': 'department'},
        )
        self.assertEqual(result.status, Status.INVALID)
        mocked.assert_not_called()

    def test_compare_is_refused_payroll_disbursement_is_a_snapshot(self):
        result, mocked = self._run(
            {'dataset': 'payroll_disbursement', 'compare': 'previous_period'},
        )
        self.assertEqual(result.status, Status.INVALID)
        mocked.assert_not_called()
