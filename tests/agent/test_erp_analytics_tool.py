"""`query_erp_dataset` -- the ERP twin of `query_dataset` (`test_datasets_tool.py`).

Pinned here: only the declared dataset is reachable, `needs_company` produces a
question rather than a wrong total, an unreadable/unreachable ERP is
`UNAVAILABLE` not `EMPTY`, and the formatter reads the same envelope
`ai_access` actually returns (`{'service': 'erp', 'data': {...}}`).
"""
from unittest import mock

from django.test import SimpleTestCase

from agent.budget import BUDGETS, Tier
from agent.tools.catalog.erp import analytics
from agent.tools.registry import ToolContext
from agent.tools.results import Status
from authentication.access_client import AccessSnapshot

ADVANCED = BUDGETS[Tier.ADVANCED]

GROUPS_PAYLOAD = {
    'service': 'erp',
    'data': {
        'needs_company': False,
        'has_scope': True,
        'total': 5,
        'group_count': 2,
        'by_severity': {'critical': 1, 'warning': 1},
        'groups': [
            {'key': 'ledger_out_of_balance', 'label': 'Ledger out of balance',
             'severity': 'critical', 'count': 1},
            {'key': 'voucher_backlog', 'label': 'Voucher backlog',
             'severity': 'warning', 'count': 4},
        ],
    },
    'meta': {},
}

NEEDS_COMPANY_PAYLOAD = {
    'service': 'erp',
    'data': {'needs_company': True, 'has_scope': True, 'company_count': 3},
    'meta': {},
}

EMPTY_PAYLOAD = {
    'service': 'erp',
    'data': {'needs_company': False, 'has_scope': True, 'total': 0,
              'group_count': 0, 'by_severity': {}, 'groups': []},
    'meta': {},
}


def a_context():
    return ToolContext(
        user=None, user_token='token', conversation_id='c',
        company_reference_id=4, budget=ADVANCED,
        access=AccessSnapshot(
            username='asha',
            permissions={'accounting-reports': ['view']},
            companies=({'id': 4, 'name': 'Tanvir Constructions Ltd'},),
        ),
    )


class DatasetNameTests(SimpleTestCase):

    def test_an_undeclared_dataset_is_refused(self):
        result = analytics.query_erp_dataset({'dataset': 'not_a_real_one'}, a_context())
        self.assertEqual(result.status, Status.INVALID)

    def test_a_missing_dataset_is_refused(self):
        result = analytics.query_erp_dataset({}, a_context())
        self.assertEqual(result.status, Status.INVALID)


def a_cash_context():
    """Holds `cash-management` but not `accounting-reports`/`project-reports`
    -- for proving the per-dataset gate, not just the tool-level OR."""
    return ToolContext(
        user=None, user_token='token', conversation_id='c',
        company_reference_id=4, budget=ADVANCED,
        access=AccessSnapshot(
            username='asha',
            permissions={'cash-management': ['view']},
            companies=({'id': 4, 'name': 'Tanvir Constructions Ltd'},),
        ),
    )


class PerDatasetPermissionTests(SimpleTestCase):
    """The tool's own `requires` is an OR across three ERP permissions, so it
    can be offered to someone holding only one of them -- but each dataset
    still needs its own specific one, checked inside the handler."""

    def test_a_caller_without_the_datasets_permission_is_denied(self):
        with mock.patch.object(analytics, 'get') as get_mock:
            result = analytics.query_erp_dataset(
                {'dataset': 'finance_cash_position'}, a_context())

        self.assertEqual(result.status, Status.DENIED)
        self.assertIn('cash-management:view', result.missing_permissions)
        get_mock.assert_not_called()

    def test_a_caller_with_only_the_datasets_permission_is_not_denied(self):
        with mock.patch.object(analytics, 'get', return_value={
                'service': 'erp', 'data': {
                    'needs_company': False, 'has_scope': True,
                    'totals': {'gl_balance': '100.00', 'restricted': '0.00',
                               'outstanding_cheques': '0.00', 'available': '100.00'},
                    'rows': [], 'concentrated': False,
                }}):
            result = analytics.query_erp_dataset(
                {'dataset': 'finance_cash_position'}, a_cash_context())

        self.assertEqual(result.status, Status.OK)

    def test_alerts_still_works_for_the_original_permission_holder(self):
        with mock.patch.object(analytics, 'get', return_value=GROUPS_PAYLOAD):
            result = analytics.query_erp_dataset(
                {'dataset': 'finance_alerts'}, a_context())

        self.assertEqual(result.status, Status.OK)

    def test_no_access_snapshot_skips_the_pre_check(self):
        """A context with no `access` set (some code paths don't) must not
        crash the handler -- it falls through to the HTTP call, same as
        before this pre-check existed."""
        context = ToolContext(
            user=None, user_token='token', conversation_id='c',
            company_reference_id=4, budget=ADVANCED, access=None,
        )
        with mock.patch.object(analytics, 'get', return_value=GROUPS_PAYLOAD):
            result = analytics.query_erp_dataset({'dataset': 'finance_alerts'}, context)

        self.assertEqual(result.status, Status.OK)


class FinanceAlertsTests(SimpleTestCase):

    def test_open_groups_are_named_most_severe_first(self):
        with mock.patch.object(analytics, 'get', return_value=GROUPS_PAYLOAD):
            result = analytics.query_erp_dataset({'dataset': 'finance_alerts'}, a_context())

        self.assertEqual(result.status, Status.OK)
        self.assertIn('Ledger out of balance', result.text)
        self.assertIn('Voucher backlog', result.text)
        self.assertEqual(result.data['total'], 5)

    def test_no_open_groups_is_a_real_zero_not_an_absence(self):
        """Same convention as `_format_leave_summary`: a snapshot whose counts
        are all zero is still `OK` -- the zero IS the answer, not a missing
        one. `EMPTY`/`None` is reserved for a payload with nothing to read at
        all, which is a different sentence from "checked, found none"."""
        with mock.patch.object(analytics, 'get', return_value=EMPTY_PAYLOAD):
            result = analytics.query_erp_dataset({'dataset': 'finance_alerts'}, a_context())

        self.assertEqual(result.status, Status.OK)
        self.assertIn('No open finance risk signals', result.text)

    def test_needs_company_asks_rather_than_totals_across_ledgers(self):
        with mock.patch.object(analytics, 'get', return_value=NEEDS_COMPANY_PAYLOAD):
            result = analytics.query_erp_dataset({'dataset': 'finance_alerts'}, a_context())

        self.assertEqual(result.status, Status.EMPTY)
        self.assertIn('company', result.text.lower())

    def test_an_unreachable_erp_is_unavailable_not_empty(self):
        with mock.patch.object(analytics, 'get', side_effect=RuntimeError('boom')):
            result = analytics.query_erp_dataset({'dataset': 'finance_alerts'}, a_context())

        self.assertEqual(result.status, Status.UNAVAILABLE)


def all_access_context():
    """Holds every ERP permission any dataset in `_DATASETS` gates on --
    the three finance ones, `stock-analytics`/`procurement-reports`, both
    work queues' GRANTS tuples, and `inventory_inbound`'s extra AND-of
    purchasing-viewer pair -- so a generic test iterating over every
    dataset (`SharedRefusalShapeTests`) reaches each one's formatter
    instead of being denied by a permission gap unrelated to what the test
    is proving."""
    return ToolContext(
        user=None, user_token='token', conversation_id='c',
        company_reference_id=4, budget=ADVANCED,
        access=AccessSnapshot(
            username='asha',
            permissions={
                'accounting-reports': ['view'],
                'cash-management': ['view'],
                'project-reports': ['view'],
                'stock-analytics': ['view'],
                'procurement-reports': ['view'],
                'purchase-order': ['view', 'submit', 'create'],
                'manage-meterials-received': ['create', 'submit'],
                'material-issue': ['create', 'submit'],
                'stock-transfer': ['create', 'submit'],
                'stock-adjustment': ['submit'],
                'physical-count': ['create'],
                'qc-inspection': ['submit'],
                'opening-stock': ['submit'],
                'comparative-statement': ['create', 'submit'],
                'vendor-bill': ['create', 'submit'],
                'payment-management': ['create'],
            },
            companies=({'id': 4, 'name': 'Tanvir Constructions Ltd'},),
        ),
    )


class SharedRefusalShapeTests(SimpleTestCase):
    """`needs_company`/`has_scope`/`available` are handled once, centrally,
    for every dataset -- proven here across all nine rather than repeated in
    a class per dataset."""

    def test_each_dataset_asks_for_a_company_when_it_needs_one(self):
        payload = {'service': 'erp', 'data': {
            'needs_company': True, 'has_scope': True, 'company_count': 2}}
        for name in analytics._DATASETS:
            with self.subTest(dataset=name):
                with mock.patch.object(analytics, 'get', return_value=payload):
                    result = analytics.query_erp_dataset(
                        {'dataset': name}, all_access_context())
                self.assertEqual(result.status, Status.EMPTY)
                self.assertIn('company', result.text.lower())

    def test_each_dataset_reports_no_scope_as_empty(self):
        payload = {'service': 'erp', 'data': {
            'needs_company': False, 'has_scope': False, 'reason': 'no company'}}
        for name in analytics._DATASETS:
            with self.subTest(dataset=name):
                with mock.patch.object(analytics, 'get', return_value=payload):
                    result = analytics.query_erp_dataset(
                        {'dataset': name}, all_access_context())
                self.assertEqual(result.status, Status.EMPTY)

    def test_each_dataset_reports_unavailable_by_its_own_reason(self):
        payload = {'service': 'erp', 'data': {
            'needs_company': False, 'has_scope': True,
            'available': False, 'reason': 'Nothing is set up for this yet.'}}
        for name in analytics._DATASETS:
            with self.subTest(dataset=name):
                with mock.patch.object(analytics, 'get', return_value=payload):
                    result = analytics.query_erp_dataset(
                        {'dataset': name}, all_access_context())
                self.assertEqual(result.status, Status.EMPTY)
                self.assertIn('Nothing is set up for this yet.', result.text)


class FinanceCashflowTests(SimpleTestCase):

    PAYLOAD = {'service': 'erp', 'data': {
        'needs_company': False, 'has_scope': True,
        'window': {'label': 'Sep 2026'},
        'sections': [
            {'activity': 'OPERATING', 'label': 'Operating', 'amount': '500.00'},
            {'activity': 'INVESTING', 'label': 'Investing', 'amount': '-100.00'},
            {'activity': 'FINANCING', 'label': 'Financing', 'amount': '0.00'},
        ],
        'opening_cash': '1000.00', 'closing_cash': '1400.00',
        'net_change': '400.00', 'cash_movement': '400.00', 'variance': '0.00',
        'reconciles': True, 'cash_account_count': 2,
    }}

    def test_reports_the_three_sections_and_reconciliation(self):
        with mock.patch.object(analytics, 'get', return_value=self.PAYLOAD):
            result = analytics.query_erp_dataset(
                {'dataset': 'finance_cashflow'}, all_access_context())

        self.assertEqual(result.status, Status.OK)
        self.assertIn('Operating', result.text)
        self.assertIn('400.00', result.text)
        self.assertEqual(result.data['net_change'], '400.00')

    def test_a_variance_is_named_not_hidden(self):
        payload = {'service': 'erp', 'data': {
            **self.PAYLOAD['data'], 'reconciles': False, 'variance': '12.50'}}
        with mock.patch.object(analytics, 'get', return_value=payload):
            result = analytics.query_erp_dataset(
                {'dataset': 'finance_cashflow'}, all_access_context())

        self.assertIn('variance', result.text.lower())
        self.assertIn('12.50', result.text)


class FinanceCashflowSeriesTests(SimpleTestCase):

    def test_reports_the_bucketed_trend(self):
        payload = {'service': 'erp', 'data': {
            'needs_company': False, 'has_scope': True,
            'granularity': 'month', 'window': {'label': 'this year'},
            'buckets': [
                {'bucket': '2026-08', 'label': 'Aug 2026', 'operating': '100.00',
                 'investing': '0.00', 'financing': '0.00', 'net': '100.00',
                 'closing_cash': '1100.00'},
                {'bucket': '2026-09', 'label': 'Sep 2026', 'operating': '400.00',
                 'investing': '-100.00', 'financing': '0.00', 'net': '300.00',
                 'closing_cash': '1400.00'},
            ],
        }}
        with mock.patch.object(analytics, 'get', return_value=payload):
            result = analytics.query_erp_dataset(
                {'dataset': 'finance_cashflow_series'}, all_access_context())

        self.assertEqual(result.status, Status.OK)
        self.assertIn('Aug 2026', result.text)
        self.assertIn('Sep 2026', result.text)

    def test_an_empty_series_is_empty_not_a_crash(self):
        payload = {'service': 'erp', 'data': {
            'needs_company': False, 'has_scope': True, 'buckets': []}}
        with mock.patch.object(analytics, 'get', return_value=payload):
            result = analytics.query_erp_dataset(
                {'dataset': 'finance_cashflow_series'}, all_access_context())

        self.assertEqual(result.status, Status.EMPTY)


class FinanceCashPositionTests(SimpleTestCase):

    def test_reports_totals_and_the_top_accounts(self):
        payload = {'service': 'erp', 'data': {
            'needs_company': False, 'has_scope': True,
            'as_of': '2026-09-29',
            'totals': {'gl_balance': '5000.00', 'restricted': '500.00',
                       'outstanding_cheques': '100.00', 'available': '4500.00'},
            'rows': [{'key': 'a1', 'label': 'BRAC Bank · Current', 'value': '3000.00'},
                     {'key': 'a2', 'label': 'DBBL · Current', 'value': '1500.00'}],
            'concentrated': True, 'concentration_pct': 66.7,
            'concentration_account': 'BRAC Bank · Current',
        }}
        with mock.patch.object(analytics, 'get', return_value=payload):
            result = analytics.query_erp_dataset(
                {'dataset': 'finance_cash_position'}, all_access_context())

        self.assertEqual(result.status, Status.OK)
        self.assertIn('4,500.00', result.text)
        self.assertIn('BRAC Bank', result.text)
        self.assertEqual(result.data['totals']['available'], '4500.00')


class FinanceCashForecastTests(SimpleTestCase):

    def test_reports_the_projection_and_runway(self):
        payload = {'service': 'erp', 'data': {
            'needs_company': False, 'has_scope': True,
            'generated_at': '2026-09-20T10:00:00+00:00', 'stale_days': 9,
            'horizon': 'MONTHLY', 'opening_balance': '1000.00',
            'closing_balance': '-200.00', 'first_negative_date': '2026-10-05',
            'runway_days': 15,
            'buckets': [{'bucket': '2026-10-05', 'label': '05 Oct', 'inflow': '0.00',
                         'outflow': '1200.00', 'net': '-1200.00', 'running_balance': '-200.00'}],
        }}
        with mock.patch.object(analytics, 'get', return_value=payload):
            result = analytics.query_erp_dataset(
                {'dataset': 'finance_cash_forecast'}, all_access_context())

        self.assertEqual(result.status, Status.OK)
        self.assertIn('2026-10-05', result.text)
        self.assertIn('15', result.text)

    def test_no_forecast_generated_is_reported_as_unavailable(self):
        payload = {'service': 'erp', 'data': {
            'needs_company': False, 'has_scope': True, 'available': False,
            'reason': 'No cash forecast has been generated for this company yet.',
            'buckets': [],
        }}
        with mock.patch.object(analytics, 'get', return_value=payload):
            result = analytics.query_erp_dataset(
                {'dataset': 'finance_cash_forecast'}, all_access_context())

        self.assertEqual(result.status, Status.EMPTY)
        self.assertIn('No cash forecast has been generated', result.text)


class FinanceMarginsTests(SimpleTestCase):

    def test_reports_net_margin_and_expense_mix(self):
        payload = {'service': 'erp', 'data': {
            'needs_company': False, 'has_scope': True,
            'window': {'label': 'Sep 2026'},
            'income': '1000.00', 'expenditure': '600.00', 'result': '400.00',
            'net_margin': 40.0, 'gross_available': False,
            'expense_mix': [{'key': 'a', 'label': 'Rent', 'value': '300.00', 'share': 50.0}],
        }}
        with mock.patch.object(analytics, 'get', return_value=payload):
            result = analytics.query_erp_dataset(
                {'dataset': 'finance_margins'}, all_access_context())

        self.assertEqual(result.status, Status.OK)
        self.assertIn('40.0', result.text)
        self.assertIn('Rent', result.text)
        self.assertNotIn('Gross margin', result.text)

    def test_gross_margin_is_reported_only_when_available(self):
        payload = {'service': 'erp', 'data': {
            'needs_company': False, 'has_scope': True,
            'window': {'label': 'Sep 2026'},
            'income': '1000.00', 'expenditure': '600.00', 'result': '400.00',
            'net_margin': 40.0, 'gross_available': True,
            'gross_margin': 55.0, 'cogs': '450.00', 'expense_mix': [],
        }}
        with mock.patch.object(analytics, 'get', return_value=payload):
            result = analytics.query_erp_dataset(
                {'dataset': 'finance_margins'}, all_access_context())

        self.assertIn('Gross margin', result.text)
        self.assertIn('55.0', result.text)

    def test_gross_available_but_no_income_never_prints_none_percent(self):
        """The live bug, reproduced and pinned: `gross_margin` is `None`,
        not zero, when income is zero -- the same "no ratio" convention
        `net_margin` already uses. Found live against real true_test data
        (a month with 0.00 income): printing it unconditionally read
        "Gross margin None%"."""
        payload = {'service': 'erp', 'data': {
            'needs_company': False, 'has_scope': True,
            'window': {'label': 'Sep 2026'},
            'income': '0.00', 'expenditure': '178425.00', 'result': '-178425.00',
            'net_margin': None, 'gross_available': True,
            'gross_margin': None, 'cogs': '0.00', 'expense_mix': [],
        }}
        with mock.patch.object(analytics, 'get', return_value=payload):
            result = analytics.query_erp_dataset(
                {'dataset': 'finance_margins'}, all_access_context())

        self.assertNotIn('None%', result.text)
        self.assertIn('No gross margin', result.text)


class FinanceApAgeingTests(SimpleTestCase):

    def test_reports_ap_and_gr_ir_with_top_suppliers(self):
        payload = {'service': 'erp', 'data': {
            'needs_company': False, 'has_scope': True, 'as_of': '2026-09-29',
            'ap': {'total': '2000.00', 'by_bucket': [], 'overdue_90': '500.00'},
            'gr_ir': {'total': '300.00', 'by_bucket': [], 'overdue_90': '0.00',
                      'note': 'GR-IR note'},
            'grand_total': '2300.00',
            'suppliers': [{'key': 's1', 'label': 'Acme Steel', 'value': '1200.00',
                           'ap': '1200.00', 'gr_ir': '0.00', 'overdue_90': '500.00'}],
            'supplier_count': 1,
        }}
        with mock.patch.object(analytics, 'get', return_value=payload):
            result = analytics.query_erp_dataset(
                {'dataset': 'finance_ap_ageing'}, all_access_context())

        self.assertEqual(result.status, Status.OK)
        self.assertIn('Acme Steel', result.text)
        self.assertIn('2,300.00', result.text)


class FinanceArByPartyTests(SimpleTestCase):

    def test_reports_the_control_balance_by_party(self):
        payload = {'service': 'erp', 'data': {
            'needs_company': False, 'has_scope': True, 'as_of': '2026-09-29',
            'total': '5000.00', 'party_count': 2,
            'rows': [{'key': 'p1', 'label': 'Client A', 'value': '3000.00'},
                     {'key': 'p2', 'label': 'Client B', 'value': '2000.00'}],
            'ageing_available': False,
            'ageing_reason': 'no sales invoice exists to age from',
        }}
        with mock.patch.object(analytics, 'get', return_value=payload):
            result = analytics.query_erp_dataset(
                {'dataset': 'finance_ar_by_party'}, all_access_context())

        self.assertEqual(result.status, Status.OK)
        self.assertIn('Client A', result.text)
        self.assertIn('not an ageing', result.text.lower())


class FinanceBudgetVarianceTests(SimpleTestCase):

    def test_reports_totals_and_worst_overruns(self):
        payload = {'service': 'erp', 'data': {
            'needs_company': False, 'has_scope': True, 'as_at': '2026-09-01',
            'is_stale_sync': True, 'stale_days': 10,
            'totals': {'planned': '10000.00', 'committed': '4000.00',
                       'actual': '7000.00', 'spent': '11000.00',
                       'variance': '-1000.00', 'variance_pct': -10.0,
                       'utilisation_pct': 110.0, 'over_budget': True},
            'by_project': [{'key': 'pr1', 'label': 'Site A', 'variance': '-800.00',
                            'over_budget': True}],
            'version_count': 1, 'project_count': 1,
        }}
        with mock.patch.object(analytics, 'get', return_value=payload):
            result = analytics.query_erp_dataset(
                {'dataset': 'finance_budget_variance'}, all_access_context())

        self.assertEqual(result.status, Status.OK)
        self.assertIn('over budget', result.text.lower())
        self.assertIn('Site A', result.text)

    def test_a_large_favourable_variance_is_never_worded_as_an_overrun(self):
        """The live bug, reproduced and pinned: `variance = planned - spent`,
        so a large POSITIVE variance on a project nowhere near its budget is
        money left over, not an overrun -- a real true_test project 97%
        under plan was once worded "over budget by 115,190,980" because nothing
        on the line said which direction a big number went."""
        payload = {'service': 'erp', 'data': {
            'needs_company': False, 'has_scope': True, 'as_at': '2026-09-23',
            'is_stale_sync': False, 'stale_days': 6,
            'totals': {'planned': '118000000.00', 'committed': '2809020.00',
                       'actual': '0.00', 'spent': '2809020.00',
                       'variance': '115190980.00', 'variance_pct': 97.6,
                       'utilisation_pct': 2.4, 'over_budget': False},
            'by_project': [{'key': 'PMP10201', 'label': 'PMP Pangaon',
                            'variance': '115190980.00', 'over_budget': False}],
            'version_count': 1, 'project_count': 1,
        }}
        with mock.patch.object(analytics, 'get', return_value=payload):
            result = analytics.query_erp_dataset(
                {'dataset': 'finance_budget_variance'}, all_access_context())

        self.assertIn('115,190,980.00 under budget', result.text)
        self.assertIn('No individual project is over budget', result.text)
        self.assertNotIn('PMP Pangaon', result.text)

    def test_no_sync_yet_is_reported_as_unavailable(self):
        payload = {'service': 'erp', 'data': {
            'needs_company': False, 'has_scope': True, 'available': False,
            'reason': 'No budget variance has been materialised for this company.',
            'totals': None, 'by_cost_type': [], 'by_project': [],
        }}
        with mock.patch.object(analytics, 'get', return_value=payload):
            result = analytics.query_erp_dataset(
                {'dataset': 'finance_budget_variance'}, all_access_context())

        self.assertEqual(result.status, Status.EMPTY)
        self.assertIn('No budget variance has been materialised', result.text)


class ToolSpecShapeTests(SimpleTestCase):

    def test_every_dataset_has_a_requires_entry(self):
        self.assertEqual(set(analytics._DATASETS), set(analytics._REQUIRES))

    def test_every_dataset_has_a_formatter(self):
        self.assertEqual(set(analytics._DATASETS), set(analytics._FORMATTERS))

    def test_every_dataset_has_a_label(self):
        self.assertEqual(set(analytics._DATASETS), set(analytics._LABELS))


def a_stock_context():
    """Holds `stock-analytics` only -- not `procurement-reports`, not the
    purchasing-viewer pair `inventory_inbound` also needs."""
    return ToolContext(
        user=None, user_token='token', conversation_id='c',
        company_reference_id=4, budget=ADVANCED,
        access=AccessSnapshot(
            username='asha', permissions={'stock-analytics': ['view']},
            companies=({'id': 4, 'name': 'Tanvir Constructions Ltd'},),
        ),
    )


def a_procurement_reports_context():
    return ToolContext(
        user=None, user_token='token', conversation_id='c',
        company_reference_id=4, budget=ADVANCED,
        access=AccessSnapshot(
            username='asha', permissions={'procurement-reports': ['view']},
            companies=({'id': 4, 'name': 'Tanvir Constructions Ltd'},),
        ),
    )


class InventoryProcurementPermissionTests(SimpleTestCase):
    """The AND-of-two gate on `inventory_inbound`, and the ANY-of-ten GRANTS
    gates on the two work queues -- not covered by `PerDatasetPermissionTests`
    above, which only exercises the three OR'd finance permissions."""

    def test_inbound_needs_stock_analytics_and_a_purchasing_viewer_grant(self):
        # stock-analytics alone is not enough -- the AND half is unmet.
        with mock.patch.object(analytics, 'get') as get_mock:
            result = analytics.query_erp_dataset(
                {'dataset': 'inventory_inbound'}, a_stock_context())
        self.assertEqual(result.status, Status.DENIED)
        get_mock.assert_not_called()

    def test_inbound_answers_once_both_halves_are_held(self):
        context = ToolContext(
            user=None, user_token='token', conversation_id='c',
            company_reference_id=4, budget=ADVANCED,
            access=AccessSnapshot(
                username='asha',
                permissions={'stock-analytics': ['view'], 'purchase-order': ['view']},
                companies=({'id': 4, 'name': 'Tanvir Constructions Ltd'},),
            ),
        )
        payload = {'service': 'erp', 'data': {
            'needs_company': False, 'has_scope': True,
            'open': {'orders': 1, 'lines': 1, 'pending_value': '100.00',
                     'overdue_orders': 0, 'overdue_value': '0.00',
                     'due_soon_orders': 0, 'due_soon_value': '0.00', 'due_soon_days': 7},
            'next_due': [], 'by_supplier': [],
        }}
        with mock.patch.object(analytics, 'get', return_value=payload):
            result = analytics.query_erp_dataset(
                {'dataset': 'inventory_inbound'}, context)
        self.assertEqual(result.status, Status.OK)

    def test_a_stock_analytics_holder_cannot_reach_the_work_queue(self):
        """`inventory_work` is gated on the ten-pair GRANTS tuple, none of
        which `stock-analytics` is a member of -- proves the tool's per-
        dataset check is the specific grant, not the broader viewing one."""
        with mock.patch.object(analytics, 'get') as get_mock:
            result = analytics.query_erp_dataset(
                {'dataset': 'inventory_work'}, a_stock_context())
        self.assertEqual(result.status, Status.DENIED)
        get_mock.assert_not_called()

    def test_a_grant_holder_reaches_the_work_queue(self):
        context = ToolContext(
            user=None, user_token='token', conversation_id='c',
            company_reference_id=4, budget=ADVANCED,
            access=AccessSnapshot(
                username='asha', permissions={'material-issue': ['create']},
                companies=({'id': 4, 'name': 'Tanvir Constructions Ltd'},),
            ),
        )
        payload = {'service': 'erp', 'data': {
            'needs_company': False, 'has_scope': True, 'total': 0, 'group_count': 0,
            'groups': [],
        }}
        with mock.patch.object(analytics, 'get', return_value=payload):
            result = analytics.query_erp_dataset({'dataset': 'inventory_work'}, context)
        self.assertEqual(result.status, Status.OK)


class InventoryAttentionTests(SimpleTestCase):

    def test_open_groups_named_most_severe_first(self):
        payload = {'service': 'erp', 'data': {
            'needs_company': False, 'has_scope': True, 'total': 3, 'group_count': 1,
            'by_severity': {'danger': 1}, 'unavailable': [],
            'groups': [{'key': 'stock_idle_dead', 'label': 'Dead stock',
                        'severity': 'danger', 'count': 3}],
        }}
        with mock.patch.object(analytics, 'get', return_value=payload):
            result = analytics.query_erp_dataset(
                {'dataset': 'inventory_attention'}, a_stock_context())
        self.assertEqual(result.status, Status.OK)
        self.assertIn('Dead stock', result.text)

    def test_unavailable_checks_are_named_not_swallowed(self):
        payload = {'service': 'erp', 'data': {
            'needs_company': False, 'has_scope': True, 'total': 0, 'group_count': 0,
            'by_severity': {},
            'unavailable': [{'reason': 'No item has a minimum stock level set.'}],
            'groups': [],
        }}
        with mock.patch.object(analytics, 'get', return_value=payload):
            result = analytics.query_erp_dataset(
                {'dataset': 'inventory_attention'}, a_stock_context())
        self.assertEqual(result.status, Status.OK)
        self.assertIn('No item has a minimum stock level set.', result.text)


class InventorySummaryTests(SimpleTestCase):

    def test_reports_position_and_shortage(self):
        payload = {'service': 'erp', 'data': {
            'needs_company': False, 'has_scope': True, 'as_of': '2026-09-29',
            'position': {'value': '1000.00', 'quantity': '50.000', 'items': 10,
                         'lines': 12, 'held_value': '20.00', 'held_lines': 1},
            'warehouses': {'visible': 2, 'active': 2}, 'by_status': [],
            'by_category': {'top': [], 'other': '0.00', 'total': '1000.00'},
            'by_warehouse': {'top': [], 'other': '0.00', 'total': '1000.00'},
            'shortage': {'available': True, 'below': 2, 'out': 1, 'rows': []},
        }}
        with mock.patch.object(analytics, 'get', return_value=payload):
            result = analytics.query_erp_dataset(
                {'dataset': 'inventory_summary'}, a_stock_context())
        self.assertEqual(result.status, Status.OK)
        self.assertIn('2 item(s) below minimum stock', result.text)


class InventoryFlowTests(SimpleTestCase):

    def test_reports_totals_and_top_issued(self):
        payload = {'service': 'erp', 'data': {
            'needs_company': False, 'has_scope': True,
            'period': {'from': '2026-09-01', 'to': '2026-09-29', 'days': 29},
            'totals': {'opening_value': '100.00', 'closing_value': '150.00',
                       'average_inventory': '125.00', 'received': '80.00',
                       'consumed': '30.00', 'transfers_in': '0.00',
                       'transfers_out': '0.00', 'movements': 12},
            'turnover': {'period': '0.24', 'annualised': '3.02',
                         'days_on_hand': 121, 'rating': 'slow'},
            'top_issued': [{'name': 'Cement', 'value': '20.00'}],
            'consumed_items': 1, 'cover': {'at_risk': 0, 'threshold_days': 7, 'rows': []},
            'destinations': [],
        }}
        with mock.patch.object(analytics, 'get', return_value=payload):
            result = analytics.query_erp_dataset(
                {'dataset': 'inventory_flow'}, a_stock_context())
        self.assertEqual(result.status, Status.OK)
        self.assertIn('Cement', result.text)
        self.assertIn('121 days on hand', result.text)


class InventorySeriesTests(SimpleTestCase):

    def test_reports_a_monthly_trend(self):
        payload = {'service': 'erp', 'data': {
            'needs_company': False, 'has_scope': True,
            'buckets': [
                {'month': '2026-08-01', 'received': '10.00', 'consumed': '5.00',
                 'transfers_in': '0.00', 'transfers_out': '0.00'},
                {'month': '2026-09-01', 'received': '20.00', 'consumed': '8.00',
                 'transfers_in': '0.00', 'transfers_out': '0.00'},
            ],
        }}
        with mock.patch.object(analytics, 'get', return_value=payload):
            result = analytics.query_erp_dataset(
                {'dataset': 'inventory_series'}, a_stock_context())
        self.assertEqual(result.status, Status.OK)
        self.assertIn('2026-08-01', result.text)
        self.assertIn('2026-09-01', result.text)


class InventoryInboundTests(SimpleTestCase):

    def test_an_overdue_row_reads_overdue_not_a_bare_negative(self):
        """`InboundGoods._next_due`'s `days` is `(expected - today).days` --
        negative once the expected date has passed. Found live against real
        true_test data (146 of 148 open orders there were overdue): printed
        bare, it read "-302 day(s)", which looks like a typo, not an overdue
        order. Reproduces the exact shape the live payload had."""
        payload = {'service': 'erp', 'data': {
            'needs_company': False, 'has_scope': True,
            'open': {'orders': 1, 'lines': 1, 'pending_value': '100.00',
                     'overdue_orders': 1, 'overdue_value': '100.00',
                     'due_soon_orders': 0, 'due_soon_value': '0.00', 'due_soon_days': 7},
            'next_due': [{'po_no': 'PO-1', 'supplier': 'Acme', 'expected': '2025-12-01',
                          'days': -302, 'value': '100.00', 'lines': 1}],
            'by_supplier': [],
        }}
        with mock.patch.object(analytics, 'get', return_value=payload):
            result = analytics.query_erp_dataset(
                {'dataset': 'inventory_inbound'}, all_access_context())
        self.assertEqual(result.status, Status.OK)
        self.assertIn('overdue by 302 day(s)', result.text)
        self.assertNotIn('-302', result.text)

    def test_a_future_row_reads_due_in(self):
        payload = {'service': 'erp', 'data': {
            'needs_company': False, 'has_scope': True,
            'open': {'orders': 1, 'lines': 1, 'pending_value': '100.00',
                     'overdue_orders': 0, 'overdue_value': '0.00',
                     'due_soon_orders': 1, 'due_soon_value': '100.00', 'due_soon_days': 7},
            'next_due': [{'po_no': 'PO-2', 'supplier': 'Acme', 'expected': '2026-10-05',
                          'days': 5, 'value': '100.00', 'lines': 1}],
            'by_supplier': [],
        }}
        with mock.patch.object(analytics, 'get', return_value=payload):
            result = analytics.query_erp_dataset(
                {'dataset': 'inventory_inbound'}, all_access_context())
        self.assertEqual(result.status, Status.OK)
        self.assertIn('due in 5 day(s)', result.text)


class ProcurementSummaryTests(SimpleTestCase):

    def test_reports_pipeline_and_suppliers(self):
        payload = {'service': 'erp', 'data': {
            'needs_company': False, 'has_scope': True,
            'pipeline': {'stages': [], 'total': 4, 'awaiting_po': 2,
                         'coverage': {'scoped': 4, 'total': 4}},
            'orders': {'statuses': [], 'total_count': 3},
            'flow': {'committed': '5000.00', 'received': '4000.00', 'billed': '3000.00'},
            'payables': {'invoiced_open': '1000.00', 'gr_ir_open': '500.00'},
            'suppliers': {'top': [{'label': 'Acme Steel', 'value': '2000.00'}],
                          'total_value': '5000.00', 'supplier_count': 1},
        }}
        with mock.patch.object(analytics, 'get', return_value=payload):
            result = analytics.query_erp_dataset(
                {'dataset': 'procurement_summary'}, a_procurement_reports_context())
        self.assertEqual(result.status, Status.OK)
        self.assertIn('Acme Steel', result.text)
        self.assertIn('2 still awaiting a PO', result.text)


class ProcurementPricesTests(SimpleTestCase):

    def test_reports_rising_and_falling(self):
        payload = {'service': 'erp', 'data': {
            'needs_company': False, 'has_scope': True,
            'items_compared': 5, 'net_impact': '300.00',
            'rising': [{'item': 'Rebar', 'change_pct': '12.0', 'impact': '400.00'}],
            'falling': [{'item': 'Sand', 'change_pct': '-5.0', 'impact': '-100.00'}],
        }}
        with mock.patch.object(analytics, 'get', return_value=payload):
            result = analytics.query_erp_dataset(
                {'dataset': 'procurement_prices'}, a_procurement_reports_context())
        self.assertEqual(result.status, Status.OK)
        self.assertIn('Rebar', result.text)
        self.assertIn('Sand', result.text)


class ProcurementPayablesTests(SimpleTestCase):

    def test_reports_supplier_exposure(self):
        payload = {'service': 'erp', 'data': {
            'needs_company': False, 'has_scope': True, 'as_of': '2026-09-29',
            'ap': {'total': '1000.00', 'overdue_90': '200.00', 'by_bucket': []},
            'gr_ir_total': '300.00', 'grand_total': '1300.00', 'supplier_count': 1,
            'suppliers': [{'label': 'Acme Steel', 'ap': '900.00', 'gr_ir': '100.00',
                           'total': '1000.00', 'overdue_90': '200.00'}],
            'bills': {},
        }}
        with mock.patch.object(analytics, 'get', return_value=payload):
            result = analytics.query_erp_dataset(
                {'dataset': 'procurement_payables'}, a_procurement_reports_context())
        self.assertEqual(result.status, Status.OK)
        self.assertIn('Acme Steel', result.text)

    def test_needs_company_handled_generically(self):
        with mock.patch.object(analytics, 'get', return_value=NEEDS_COMPANY_PAYLOAD):
            result = analytics.query_erp_dataset(
                {'dataset': 'procurement_payables'}, a_procurement_reports_context())
        self.assertEqual(result.status, Status.EMPTY)
