"""`query_ledger` -- ledger questions answered with a verdict.

Three things are pinned here, in the order they can hurt:

1. **What is sent.** A year is a fiscal year and goes as `fy=`, never as dates
   this service worked out; a position is as at ONE date; a period still
   running stops at today.
2. **What is said.** The verdict line and every caveat are built in Python from
   ERP's own figures -- the model is handed sentences, not rows to rank.
3. **What is not said.** Two accounts that fit a name are a question, a missing
   control account is a reason, and neither is ever a number.

The payloads are the shapes `TCL ERP API/analytics/finance/ledger.py` returns,
taken from its own tests' ledger.
"""
from datetime import date
from unittest import mock

from django.test import SimpleTestCase

from agent.budget import BUDGETS, Tier
from agent.tools import catalog, router  # noqa: F401  (registers the catalogue)
from agent.tools.catalog.erp import ledger
from agent.tools.registry import ToolContext, all_specs, get_tool
from agent.tools.results import Status
from authentication.access_client import AccessSnapshot
from service_gateway.client import ServiceError, ServiceUnavailable

ADVANCED = BUDGETS[Tier.ADVANCED]
MINIMAL = BUDGETS[Tier.MINIMAL]

TODAY = date(2026, 10, 5)

BASE = {'needs_company': False, 'has_scope': True, 'available': True,
        'chart': 'Mother COA'}

POSITION = {
    **BASE,
    'as_of': '2026-10-05', 'period_start': '2026-07-01',
    'fiscal_year': 'FY2027 (1 Jul 2026 – 30 Jun 2027)',
    'assets': '1500.00', 'liabilities': '200.00', 'equity_posted': '1000.00',
    'retained_brought_forward': '120.00', 'profit_for_period': '180.00',
    'equity_total': '1300.00', 'difference': '0.00', 'balances': True,
    'liabilities_to_assets': 13.333333, 'negative_equity': False,
    'top_assets': [
        {'code': '11', 'name': 'Bank', 'value': '1000.00', 'share': 66.666},
        {'code': '12', 'name': 'Receivables', 'value': '500.00', 'share': 33.333},
    ],
    'top_liabilities': [
        {'code': '21', 'name': 'Payables', 'value': '200.00', 'share': 100.0}],
    'top_equity': [
        {'code': '6', 'name': 'Share Capital', 'value': '1000.00', 'share': 76.92}],
    'basis': 'Posted entries only.',
}

PERFORMANCE = {
    **BASE,
    'window': {'from': '2026-07-01', 'to': '2026-10-05', 'label': 'Jul – Oct 2026'},
    'fiscal_year': 'FY2027 (1 Jul 2026 – 30 Jun 2027)', 'to_date': True,
    'income': '500.00', 'expenses': '200.00', 'profit': '300.00',
    'margin': 60.0, 'loss': False,
    'top_revenue': [{'code': '31', 'name': 'Sales', 'value': '500.00', 'share': 100.0}],
    'top_expenses': [{'code': '41', 'name': 'Rent', 'value': '200.00', 'share': 100.0}],
}

COMPARED = {
    **PERFORMANCE,
    'comparison': {'mode': 'prior_year', 'from': '2025-07-01', 'to': '2025-10-05',
                   'label': 'Jul – Oct 2025', 'income': '300.00',
                   'expenses': '100.00', 'profit': '200.00', 'margin': 66.67,
                   'loss': False},
    'change': {
        'income': {'amount': '200.00', 'pct': 66.666, 'direction': 'up'},
        'expenses': {'amount': '100.00', 'pct': 100.0, 'direction': 'up'},
        'profit': {'amount': '100.00', 'pct': 50.0, 'direction': 'up'},
    },
    'top_changes': [
        {'code': '31', 'name': 'Sales', 'section': 'income', 'value': '500.00',
         'prior': '300.00', 'change': '200.00'},
        {'code': '41', 'name': 'Rent', 'section': 'expenses', 'value': '200.00',
         'prior': '100.00', 'change': '100.00'},
    ],
}


def _row(label, value, share, code=None, **extra):
    return {'key': label, 'label': label, 'code': code, 'value': value,
            'share': share, 'untagged': False, **extra}


PARTIES = {
    **BASE,
    'as_of': '2026-10-05', 'entity_type': 'SUPPLIER', 'meaning': 'owed_to_party',
    'basis_kind': 'control_account',
    'control_accounts': [{'code': '21', 'name': 'Payables'}], 'account_count': 1,
    'total': '1350.00', 'party_count': 3,
    'rows': [_row('Acme Ltd', '900.00', 66.666, 'SUP-001'),
             _row('Beta Traders', '400.00', 29.629, 'SUP-002')],
    'top': _row('Acme Ltd', '900.00', 66.666, 'SUP-001'),
    'concentration_top3_share': 96.296,
    'contrary_rows': [_row('Gamma Steel', '-150.00', None, 'SUP-003')],
    'contrary_count': 1, 'contrary_total': '-150.00',
    'untagged_amount': '200.00', 'untagged_share': 14.814,
    'excluded_ap_accounts': [], 'excluded_bill_count': 0,
}

ACCOUNT = {
    **BASE,
    'account': {'code': '21', 'name': 'Payables', 'account_type': 'EQUITY & LIABILITIES',
                'is_header': True, 'path': 'Liabilities / Payables'},
    'matched_by': 'name', 'statement': 'balance_sheet',
    'window': {'from': '2026-07-01', 'to': '2026-10-05', 'label': 'Jul – Oct 2026'},
    'as_of': '2026-10-05', 'fiscal_year': 'FY2027 (1 Jul 2026 – 30 Jun 2027)',
    'opening': '50.00', 'debit': '0.00', 'credit': '150.00', 'movement': '150.00',
    'closing': '200.00', 'normal_side': 'CREDIT', 'contrary': False,
    'children': [{'code': '211', 'name': 'Trade payables', 'closing': '200.00',
                  'share': 100.0, 'is_header': False}],
    'child_count': 1,
}


def a_context(permissions=None, companies=None):
    context = ToolContext(
        user=None, user_token='token', conversation_id='c',
        company_reference_id=4, budget=ADVANCED,
        access=AccessSnapshot(
            username='asha',
            permissions={'accounting-reports': ['view']} if permissions is None else permissions,
            companies=({'id': 4, 'name': 'Tanvir Constructions Ltd'},),
        ),
    )
    # What `_scope.companies_for` caches on the context after asking ERP.
    context._erp_companies = companies or [
        {'id': 'uuid-own', 'name': 'Tanvir Constructions Ltd', 'reference_id': '4'}]
    return context


class LedgerToolTestCase(SimpleTestCase):

    def run_tool(self, arguments, data=None, context=None, **get_kwargs):
        if data is not None:
            get_kwargs.setdefault('return_value', {'service': 'erp', 'data': data})
        with mock.patch.object(ledger, 'get', **get_kwargs) as get_mock, \
                mock.patch.object(ledger, 'date', wraps=date) as today:
            today.today.return_value = TODAY
            result = ledger.query_ledger(arguments, context or a_context())
        self.sent = get_mock.call_args.args[2] if get_mock.called else None
        self.calls = get_mock.call_count
        return result


# ---------------------------------------------------------------------------
# what is sent


class WindowTests(LedgerToolTestCase):

    def test_nothing_named_sends_no_dates_and_lets_erp_choose(self):
        self.run_tool({'view': 'performance'}, PERFORMANCE)

        self.assertEqual(self.sent, {'dataset': 'finance.performance'})

    def test_a_year_is_the_fiscal_year_and_is_never_turned_into_dates(self):
        for period, selector in (('this_year', 'current'), ('last_year', 'previous'),
                                 ('this_fiscal_year', 'current'),
                                 ('last_fiscal_year', 'previous')):
            with self.subTest(period=period):
                self.run_tool({'view': 'performance', 'period': period}, PERFORMANCE)
                self.assertEqual(self.sent['fy'], selector)
                self.assertNotIn('date_from', self.sent)
                self.assertNotIn('date_to', self.sent)

    def test_a_numbered_fiscal_year_goes_as_its_end_year(self):
        self.run_tool({'view': 'position', 'fiscal_year': 2026}, POSITION)

        self.assertEqual(self.sent['fy'], '2026')
        self.assertNotIn('as_of', self.sent)

    def test_a_finished_calendar_period_is_sent_whole(self):
        self.run_tool({'view': 'performance', 'period': 'last_month'}, PERFORMANCE)

        self.assertEqual(self.sent['date_from'], '2026-09-01')
        self.assertEqual(self.sent['date_to'], '2026-09-30')

    def test_a_period_still_running_stops_at_today(self):
        self.run_tool({'view': 'performance', 'period': 'this_month'}, PERFORMANCE)

        self.assertEqual(self.sent['date_from'], '2026-10-01')
        self.assertEqual(self.sent['date_to'], '2026-10-05')

    def test_a_single_day_is_a_one_day_window(self):
        self.run_tool({'view': 'performance', 'date': '2026-03-03'}, PERFORMANCE)

        self.assertEqual(self.sent['date_from'], '2026-03-03')
        self.assertEqual(self.sent['date_to'], '2026-03-03')

    def test_a_position_is_as_at_one_date(self):
        cases = (
            ({'date': '2026-03-31'}, '2026-03-31'),
            ({'date_from': '2026-01-01', 'date_to': '2026-03-31'}, '2026-03-31'),
            ({'period': 'last_month'}, '2026-09-30'),
            # Not the 31st: that has not happened yet.
            ({'period': 'this_month'}, '2026-10-05'),
        )
        for arguments, expected in cases:
            with self.subTest(arguments=arguments):
                self.run_tool({'view': 'position', **arguments}, POSITION)
                self.assertEqual(self.sent['as_of'], expected)
                self.assertNotIn('date_from', self.sent)

    def test_the_most_specific_date_wins(self):
        self.run_tool({'view': 'performance', 'date': '2026-03-03',
                       'period': 'last_year', 'fiscal_year': 2025}, PERFORMANCE)

        self.assertEqual(self.sent['date_from'], '2026-03-03')
        self.assertNotIn('fy', self.sent)

    def test_a_reversed_range_is_put_the_right_way_round(self):
        self.run_tool({'view': 'performance', 'date_from': '2026-03-31',
                       'date_to': '2026-01-01'}, PERFORMANCE)

        self.assertEqual(self.sent['date_from'], '2026-01-01')
        self.assertEqual(self.sent['date_to'], '2026-03-31')

    def test_bad_dates_and_periods_make_no_call(self):
        for arguments in ({'date': '3 March'}, {'date_from': '2026-01-01'},
                          {'period': 'next_decade'}, {'fiscal_year': 'soon'},
                          {'fiscal_year': 26}):
            with self.subTest(arguments=arguments):
                result = self.run_tool({'view': 'performance', **arguments}, PERFORMANCE)
                self.assertEqual(result.status, Status.INVALID)
                self.assertEqual(self.calls, 0)


class ArgumentTests(LedgerToolTestCase):

    def test_an_unknown_view_is_refused(self):
        for arguments in ({}, {'view': 'trial_balance'}):
            with self.subTest(arguments=arguments):
                result = self.run_tool(arguments, POSITION)
                self.assertEqual(result.status, Status.INVALID)
                self.assertEqual(self.calls, 0)

    def test_comparisons_use_erps_names(self):
        for compare, sent in (('previous_period', 'prior_period'),
                              ('same_period_last_year', 'prior_year')):
            with self.subTest(compare=compare):
                self.run_tool({'view': 'performance', 'compare': compare}, COMPARED)
                self.assertEqual(self.sent['comparative'], sent)

    def test_a_comparison_is_only_for_performance(self):
        self.run_tool({'view': 'position', 'compare': 'previous_period'}, POSITION)

        self.assertNotIn('comparative', self.sent)

    def test_a_named_chart_is_passed_as_said(self):
        self.run_tool({'view': 'position', 'chart': ' Dhaka Branch '}, POSITION)

        self.assertEqual(self.sent['coa_entity'], 'Dhaka Branch')

    def test_an_account_balance_needs_an_account(self):
        result = self.run_tool({'view': 'account_balance'}, ACCOUNT)

        self.assertEqual(result.status, Status.INVALID)
        self.assertEqual(self.calls, 0)

    def test_the_account_is_passed_as_said(self):
        self.run_tool({'view': 'account_balance', 'account': 'trade payables'}, ACCOUNT)

        self.assertEqual(self.sent['account'], 'trade payables')
        self.assertEqual(self.sent['dataset'], 'finance.account_balance')

    def test_parties_default_to_suppliers(self):
        self.run_tool({'view': 'party_balances'}, PARTIES)

        self.assertEqual(self.sent['entity_type'], 'SUPPLIER')
        self.assertNotIn('party', self.sent)
        self.assertNotIn('include_grir', self.sent)

    def test_a_named_party_its_kind_and_grir_are_sent(self):
        self.run_tool({'view': 'party_balances', 'party': 'Acme', 'party_type': 'Customer',
                       'include_grir': True}, PARTIES)

        self.assertEqual(self.sent['party'], 'Acme')
        self.assertEqual(self.sent['entity_type'], 'CUSTOMER')
        self.assertEqual(self.sent['include_grir'], 'true')

    def test_an_unknown_kind_of_party_makes_no_call(self):
        result = self.run_tool({'view': 'party_balances', 'party_type': 'landlord'}, PARTIES)

        self.assertEqual(result.status, Status.INVALID)
        self.assertEqual(self.calls, 0)


# ---------------------------------------------------------------------------
# who may ask, and for which company


class AccessTests(LedgerToolTestCase):

    def test_without_the_report_permission_it_is_denied_before_any_call(self):
        result = self.run_tool(
            {'view': 'position'}, POSITION,
            context=a_context(permissions={'cash-management': ['view']}))

        self.assertEqual(result.status, Status.DENIED)
        self.assertEqual(result.missing_permissions, ('accounting-reports:view',))
        self.assertEqual(self.calls, 0)

    def test_the_tool_is_only_offered_on_the_same_permission(self):
        self.assertEqual(get_tool('query_ledger').requires, ledger.REQUIRES)

    def test_one_company_sends_no_company(self):
        self.run_tool({'view': 'position'}, POSITION)

        self.assertNotIn('company_id', self.sent)

    def test_several_companies_means_their_own_unless_one_is_named(self):
        companies = [
            {'id': 'uuid-own', 'name': 'Tanvir Constructions Ltd', 'reference_id': '4'},
            {'id': 'uuid-other', 'name': 'Madina Cement Industries', 'reference_id': '9'},
        ]

        result = self.run_tool({'view': 'position'}, POSITION,
                               context=a_context(companies=companies))
        self.assertEqual(self.sent['company_id'], 'uuid-own')
        self.assertIn('Tanvir Constructions Ltd only', result.note)

        self.run_tool({'view': 'position', 'company': 'Madina Cement Industries'},
                      POSITION, context=a_context(companies=companies))
        self.assertEqual(self.sent['company_id'], 'uuid-other')

    def test_erp_asking_for_a_company_is_a_question_not_a_total(self):
        result = self.run_tool(
            {'view': 'position'},
            {'needs_company': True, 'has_scope': True, 'company_count': 3,
             'available': False})

        self.assertEqual(result.status, Status.EMPTY)
        self.assertIn('one company chosen first', result.text)


class FailureTests(LedgerToolTestCase):

    def test_erp_down_is_unavailable_not_empty(self):
        for error in (RuntimeError('boom'),
                      ServiceUnavailable('erp is not reachable', status_code=503)):
            with self.subTest(error=error):
                result = self.run_tool({'view': 'position'}, side_effect=error)
                self.assertEqual(result.status, Status.UNAVAILABLE)

    def test_a_400_is_erp_saying_what_was_wrong_and_is_passed_on(self):
        message = ("'chittagong' is not a chart of accounts for this company. "
                   "Available charts: Mother COA, Location — Dhaka Branch (L1).")

        result = self.run_tool(
            {'view': 'position', 'chart': 'chittagong'},
            side_effect=ServiceError(message, status_code=400, service='erp'))

        self.assertEqual(result.status, Status.EMPTY)
        self.assertIn('Dhaka Branch', result.text)
        self.assertIn('Do not choose', result.note)

    def test_an_unavailable_reason_is_given_as_it_came(self):
        reason = ('No accounts payable control account is configured for this '
                  'company, so the ledger has no account to read these balances from.')

        result = self.run_tool(
            {'view': 'party_balances'},
            {**BASE, 'available': False, 'reason': reason, 'rows': [], 'total': None})

        self.assertEqual(result.status, Status.EMPTY)
        self.assertEqual(result.text, reason)

    def test_two_accounts_that_fit_are_asked_about_never_chosen_between(self):
        result = self.run_tool(
            {'view': 'account_balance', 'account': 'ables'},
            {**BASE, 'available': False, 'ambiguous': True, 'candidate_count': 2,
             'reason': 'More than one account matches "ables".',
             'candidates': [
                 {'code': '12', 'name': 'Receivables', 'path': 'Assets / Receivables'},
                 {'code': '21', 'name': 'Payables', 'path': 'Liabilities / Payables'}]})

        self.assertEqual(result.status, Status.EMPTY)
        self.assertEqual(
            result.text,
            'Which account do you mean: 12 Receivables (under Assets); '
            '21 Payables (under Liabilities)?')
        self.assertIn('Do not pick', result.note)

    def test_more_matches_than_listed_says_so(self):
        result = self.run_tool(
            {'view': 'account_balance', 'account': '2'},
            {**BASE, 'available': False, 'ambiguous': True, 'candidate_count': 40,
             'candidates': [{'code': '21', 'name': 'Payables', 'path': ''}]})

        self.assertIn('40 match in all', result.text)

    def test_two_suppliers_that_fit_are_asked_about(self):
        result = self.run_tool(
            {'view': 'party_balances', 'party': 'acme'},
            {**BASE, 'available': False, 'ambiguous': True, 'rows': [], 'total': None,
             'candidates': [{'code': 'SUP-009', 'name': 'Acme Logistics'},
                            {'code': 'SUP-001', 'name': 'Acme Ltd'}]})

        self.assertEqual(result.status, Status.EMPTY)
        self.assertIn('SUP-009 Acme Logistics; SUP-001 Acme Ltd', result.text)

    def test_nobody_by_that_name_is_said_plainly(self):
        result = self.run_tool(
            {'view': 'party_balances', 'party': 'nonesuch'},
            {**BASE, 'available': False, 'not_found': True, 'rows': [], 'total': None,
             'reason': 'No supplier matching "nonesuch" is registered.'})

        self.assertEqual(result.status, Status.EMPTY)
        self.assertIn('nonesuch', result.text)


# ---------------------------------------------------------------------------
# what is said


class PositionTextTests(LedgerToolTestCase):

    def test_the_verdict(self):
        result = self.run_tool({'view': 'position'}, POSITION)

        self.assertEqual(result.status, Status.OK)
        first, second = result.text.split('\n')[:2]
        self.assertEqual(
            first,
            'As at 5 Oct 2026: total assets 1,500.00, total liabilities 200.00, '
            'total equity 1,300.00 (posted equity 1,000.00, retained earnings '
            'brought forward 120.00, profit for FY2027 to that date 180.00).')
        self.assertEqual(
            second, 'Liabilities fund 13.3% of assets. The balance sheet balances.')
        self.assertIn('Largest assets: 11 Bank 1,000.00 (66.7%); 12 Receivables 500.00', result.text)
        self.assertTrue(result.text.endswith('Basis: ledger, posted vouchers, Mother COA chart.'))

    def test_a_sheet_that_does_not_balance_says_so_and_by_how_much(self):
        result = self.run_tool(
            {'view': 'position'},
            {**POSITION, 'balances': False, 'difference': '-40.00'})

        self.assertIn('does NOT balance', result.text)
        self.assertIn('assets are 40.00 less than liabilities plus equity', result.text)
        self.assertNotIn('The balance sheet balances', result.text)

    def test_liabilities_in_net_debit_are_not_given_as_a_share_of_assets(self):
        """From a real ledger: liabilities -1.7bn, and "fund -380.6% of assets"."""
        result = self.run_tool(
            {'view': 'position'},
            {**POSITION, 'liabilities': '-1700.00', 'liabilities_to_assets': -380.6,
             'top_liabilities': [
                 {'code': '21', 'name': 'Loan', 'value': '810.00', 'share': None}]})

        self.assertIn('Total liabilities are NEGATIVE', result.text)
        self.assertNotIn('fund', result.text)
        self.assertIn('Largest liabilities: 21 Loan 810.00.', result.text)
        self.assertNotIn('()', result.text)

    def test_negative_equity_is_called_out(self):
        result = self.run_tool({'view': 'position'}, {**POSITION, 'negative_equity': True})

        self.assertIn('Equity is NEGATIVE', result.text)

    def test_with_no_fiscal_year_the_profit_line_does_not_name_one(self):
        result = self.run_tool(
            {'view': 'position'},
            {**POSITION, 'fiscal_year': None, 'period_start': None})

        self.assertIn('result since the ledger opened 180.00', result.text)

    def test_a_named_chart_is_stated_in_the_basis(self):
        result = self.run_tool(
            {'view': 'position', 'chart': 'dhaka'},
            {**POSITION, 'chart': 'Location — Dhaka Branch (L1)'})

        self.assertIn('Location — Dhaka Branch (L1) chart', result.text)

    def test_the_model_is_told_not_to_recompute(self):
        result = self.run_tool({'view': 'position'}, POSITION)

        self.assertIn('do not add, subtract', result.note)
        self.assertNotIn('do not add, subtract', result.for_user)


class PerformanceTextTests(LedgerToolTestCase):

    def test_the_verdict_names_the_year_and_that_it_is_to_date(self):
        result = self.run_tool({'view': 'performance'}, PERFORMANCE)

        self.assertEqual(
            result.text.split('\n')[0],
            'FY2027 to date (1 Jul 2026 – 5 Oct 2026): income 500.00, expenses '
            '200.00, profit 300.00 (margin 60.0%).')
        self.assertIn('Largest expense account: 41 Rent 200.00 (100.0% of expenses).',
                      result.text)
        self.assertNotIn('Against', result.text)

    def test_a_loss_is_a_loss_not_a_negative_profit(self):
        result = self.run_tool(
            {'view': 'performance', 'date': '2026-01-15'},
            {**PERFORMANCE, 'fiscal_year': None, 'to_date': False,
             'window': {'from': '2026-01-15', 'to': '2026-01-15', 'label': '15 Jan'},
             'income': '0.00', 'profit': '-200.00', 'margin': None, 'loss': True,
             'top_revenue': []})

        self.assertEqual(
            result.text.split('\n')[0],
            '15 Jan 2026: income 0.00, expenses 200.00, a LOSS of 200.00 '
            '(there was no income).')

    def test_a_loss_on_a_sliver_of_income_quotes_no_margin(self):
        """From a real ledger: income 231,250, a loss of 62m, "margin -26951.3%"."""
        result = self.run_tool(
            {'view': 'performance'},
            {**PERFORMANCE, 'income': '231.00', 'expenses': '62556.00',
             'profit': '-62325.00', 'margin': -26951.3, 'loss': True})

        self.assertIn('a LOSS of 62,325.00.', result.text.split('\n')[0])
        self.assertNotIn('margin', result.text)

    def test_a_comparison_states_its_own_window_and_every_change(self):
        result = self.run_tool(
            {'view': 'performance', 'compare': 'same_period_last_year'}, COMPARED)

        self.assertIn(
            'Against the same period last year (1 Jul 2025 – 5 Oct 2025, profit '
            '200.00): profit is up 100.00 (+50.0%); income is up 200.00 (+66.7%); '
            'expenses are up 100.00 (+100.0%).', result.text)
        self.assertIn('Biggest movers: 31 Sales +200.00; 41 Rent +100.00.', result.text)

    def test_growth_from_nothing_has_no_percentage(self):
        change = {**COMPARED['change'],
                  'profit': {'amount': '300.00', 'pct': None, 'direction': 'up'}}

        result = self.run_tool({'view': 'performance', 'compare': 'previous_period'},
                               {**COMPARED, 'change': change,
                                'comparison': {**COMPARED['comparison'], 'mode': 'prior_period'}})

        self.assertIn('Against the previous period', result.text)
        self.assertIn('profit is up 300.00;', result.text)


class PartyTextTests(LedgerToolTestCase):

    def test_the_verdict_names_the_largest_and_its_share(self):
        result = self.run_tool({'view': 'party_balances'}, PARTIES)

        self.assertEqual(
            result.text.split('\n')[0],
            'Largest supplier liability: Acme Ltd (900.00), 66.7% of accounts '
            'payable (1,350.00) as at 5 Oct 2026.')
        self.assertIn('- Beta Traders: 400.00 (29.6%)', result.text)
        self.assertIn('(3 suppliers with a balance in all.)', result.text)
        self.assertIn('control account 21 Payables, as at 5 Oct 2026.', result.text)
        self.assertTrue(result.text.endswith('ask for payables ageing.'))

    def test_an_advance_is_a_caveat_not_a_row(self):
        result = self.run_tool({'view': 'party_balances'}, PARTIES)

        self.assertIn('1 supplier is in debit by 150.00 in total', result.text)
        self.assertNotIn('- Gamma Steel', result.text)

    def test_untagged_is_reported(self):
        result = self.run_tool({'view': 'party_balances'}, PARTIES)

        self.assertIn(
            '200.00 (14.8%) of accounts payable is not tagged to any supplier.',
            result.text)
        self.assertNotIn('ranking may be missing', result.text)

    def test_untagged_larger_than_the_top_supplier_undermines_the_ranking(self):
        result = self.run_tool(
            {'view': 'party_balances'},
            {**PARTIES, 'untagged_amount': '5000.00', 'untagged_share': 78.7})

        self.assertIn('more than the largest supplier holds', result.text)

    def test_a_control_account_in_net_debit_gives_no_shares(self):
        """From a real ledger: payables -375m, 189 of 210 suppliers in debit."""
        rows = [_row('AKS', '9990.00', None), _row('KSRM', '6163.00', None)]

        result = self.run_tool(
            {'view': 'party_balances'},
            {**PARTIES, 'rows': rows, 'top': rows[0], 'total': '-375794.00',
             'concentration_top3_share': None, 'party_count': 210,
             'contrary_count': 189, 'contrary_total': '-408967.00',
             'untagged_amount': '-18857.00', 'untagged_share': None})

        self.assertEqual(
            result.text.split('\n')[0],
            'Largest supplier liability: AKS (9,990.00) as at 5 Oct 2026. Accounts '
            'payable as a whole is in net DEBIT by 375,794.00, so no share of it is '
            'given.')
        self.assertIn('- KSRM: 6,163.00\n', result.text)
        self.assertNotIn('()', result.text)
        self.assertIn('189 suppliers are in debit by 408,967.00 in total', result.text)
        self.assertIn(
            'Postings not tagged to any supplier net to 18,857.00 on the wrong side '
            'of accounts payable.', result.text)

    def test_bills_posted_elsewhere_are_a_caveat(self):
        result = self.run_tool(
            {'view': 'party_balances'},
            {**PARTIES, 'excluded_bill_count': 3, 'excluded_ap_accounts': [
                {'code': '29', 'name': 'Other creditors', 'bill_count': 3}]})

        self.assertIn(
            '3 vendor bill(s) were posted to other payables accounts '
            '(29 Other creditors) and are NOT in these figures.', result.text)

    def test_grir_is_stated_apart_from_the_headline(self):
        rows = [dict(row, grir=grir) for row, grir in zip(PARTIES['rows'], ('300.00', '0.00'))]

        result = self.run_tool(
            {'view': 'party_balances', 'include_grir': True},
            {**PARTIES, 'rows': rows, 'grir_available': True, 'grir_total': '380.00'})

        self.assertIn(
            'Goods received but not yet invoiced: 380.00 in total, not included above.',
            result.text)
        self.assertEqual(result.display['columns'][-1], 'Received, not invoiced')
        self.assertEqual(result.display['rows'][0][-1], '300.00')

    def test_one_supplier(self):
        row = PARTIES['rows'][1]

        result = self.run_tool(
            {'view': 'party_balances', 'party': 'beta'},
            {**PARTIES, 'rows': [row], 'party_balance': '400.00', 'party_share': 29.629,
             'party_rank': 2,
             'party': {'key': 'k', 'code': 'SUP-002', 'name': 'Beta Traders'}})

        self.assertEqual(
            result.text.split('\n')[0],
            'Beta Traders (SUP-002): 400.00 owed to them as at 5 Oct 2026, 29.6% of '
            'accounts payable (1,350.00); ranked 2 of 3 by balance.')

    def test_one_supplier_owed_nothing(self):
        result = self.run_tool(
            {'view': 'party_balances', 'party': 'quiet'},
            {**PARTIES, 'rows': [], 'party_balance': '0.00', 'party_share': None,
             'party_rank': None,
             'party': {'key': 'k', 'code': None, 'name': 'Quiet Supplies'}})

        self.assertEqual(result.status, Status.OK)
        self.assertTrue(result.text.startswith(
            'Nothing is owed to Quiet Supplies on the ledger as at 5 Oct 2026.'))

    def test_one_supplier_in_advance(self):
        result = self.run_tool(
            {'view': 'party_balances', 'party': 'gamma'},
            {**PARTIES, 'rows': PARTIES['contrary_rows'], 'party_balance': '-150.00',
             'party_share': None, 'party_rank': None,
             'party': {'key': 'k', 'code': 'SUP-003', 'name': 'Gamma Steel'}})

        self.assertIn('is on the wrong side by 150.00', result.text)
        self.assertIn('not an amount owed to them', result.text)

    def test_customers_are_owed_by_not_owed_to(self):
        result = self.run_tool(
            {'view': 'party_balances', 'party_type': 'customer'},
            {**PARTIES, 'entity_type': 'CUSTOMER', 'meaning': 'owed_by_party',
             'control_accounts': [{'code': '12', 'name': 'Receivables'}],
             'contrary_count': 0, 'contrary_rows': []})

        self.assertTrue(result.text.startswith('Largest customer balance: Acme Ltd'))
        self.assertIn('of accounts receivable', result.text)
        self.assertNotIn('payables ageing', result.text)

    def test_no_balances_at_all_is_empty(self):
        result = self.run_tool(
            {'view': 'party_balances'},
            {**PARTIES, 'rows': [], 'top': None, 'total': '0.00', 'party_count': 0,
             'contrary_rows': [], 'contrary_count': 0, 'contrary_total': '0.00',
             'untagged_amount': '0.00', 'untagged_share': None})

        self.assertEqual(result.status, Status.EMPTY)

    def test_a_balance_nobody_is_tagged_to_is_still_an_answer(self):
        result = self.run_tool(
            {'view': 'party_balances'},
            {**PARTIES, 'rows': [], 'top': None, 'total': '200.00', 'party_count': 0,
             'contrary_rows': [], 'contrary_count': 0, 'contrary_total': '0.00',
             'untagged_share': 100.0})

        self.assertEqual(result.status, Status.OK)
        self.assertIn('No supplier has a balance owed to them', result.text)
        self.assertIn('The accounts payable balance is 200.00.', result.text)


class AccountTextTests(LedgerToolTestCase):

    def test_a_balance_sheet_account_leads_with_its_closing_balance(self):
        result = self.run_tool({'view': 'account_balance', 'account': 'payables'}, ACCOUNT)

        self.assertEqual(
            result.text.split('\n')[0],
            '21 Payables closed at 200.00 on 5 Oct 2026. Opening 50.00 on 1 Jul 2026, '
            'debits 0.00, credits 150.00, net movement +150.00.')
        self.assertIn('Largest accounts under it: 211 Trade payables 200.00 (100.0%).',
                      result.text)
        self.assertIn('account path Liabilities / Payables', result.text)

    def test_an_expense_account_leads_with_the_periods_movement(self):
        result = self.run_tool(
            {'view': 'account_balance', 'account': 'rent'},
            {**ACCOUNT, 'statement': 'profit_loss', 'children': [], 'child_count': 0,
             'account': {'code': '41', 'name': 'Rent', 'path': 'Expenditure / Rent'},
             'opening': '100.00', 'debit': '200.00', 'credit': '0.00',
             'movement': '200.00', 'closing': '300.00'})

        self.assertEqual(
            result.text.split('\n')[0],
            '41 Rent: 200.00 for 1 Jul 2026 – 5 Oct 2026 (debits 200.00, credits '
            '0.00). Cumulative since the ledger opened: 300.00.')

    def test_a_balance_on_the_wrong_side_is_flagged(self):
        result = self.run_tool(
            {'view': 'account_balance', 'account': 'bank'},
            {**ACCOUNT, 'contrary': True, 'normal_side': 'DEBIT', 'closing': '-3000.00',
             'account': {'code': '11', 'name': 'Bank', 'path': 'Assets / Bank'}})

        self.assertIn('closed at -3,000.00', result.text)
        self.assertIn(
            'This is a credit balance on an account that normally holds a debit',
            result.text)

    def test_since_inception_has_no_opening_date(self):
        result = self.run_tool(
            {'view': 'account_balance', 'account': 'bank'},
            {**ACCOUNT, 'window': {'from': None, 'to': '2026-10-05', 'label': ''},
             'opening': '0.00'})

        self.assertIn('Opening 0.00, debits', result.text)


# ---------------------------------------------------------------------------
# the table, the size, the routing


class DisplayTests(LedgerToolTestCase):

    CASES = (
        ({'view': 'position'}, POSITION),
        ({'view': 'performance', 'compare': 'same_period_last_year'}, COMPARED),
        ({'view': 'party_balances'}, PARTIES),
        ({'view': 'account_balance', 'account': 'payables'}, ACCOUNT),
    )

    def test_every_figure_in_the_table_is_also_in_the_text(self):
        """The table never reaches the prompt, so it may only repeat the text."""
        for arguments, data in self.CASES:
            with self.subTest(view=arguments['view']):
                result = self.run_tool(arguments, data)
                self.assertTrue(result.display['rows'])
                for row in result.display['rows']:
                    for cell in row[1:]:
                        if cell:
                            self.assertIn(cell, result.text)

    def test_the_text_fits_the_smallest_models_budget(self):
        for arguments, data in self.CASES:
            with self.subTest(view=arguments['view']):
                result = self.run_tool(arguments, data)
                self.assertLessEqual(len(result.text), 1200)

    def test_a_long_ranking_is_cut_to_eight_rows_in_both(self):
        rows = [_row(f'Supplier {index:02d}', '10.00', 2.0) for index in range(30)]

        result = self.run_tool(
            {'view': 'party_balances'},
            {**PARTIES, 'rows': rows, 'top': rows[0], 'party_count': 30})

        self.assertEqual(result.text.count('\n- Supplier'), 8)
        self.assertEqual(len(result.display['rows']), 8)
        self.assertIn('(30 suppliers with a balance in all.)', result.text)
        self.assertIn('The three largest hold 96.3%.', result.text)
        self.assertLessEqual(len(result.text), 1200)


class RoutingTests(SimpleTestCase):

    QUESTIONS = (
        'which supplier has the biggest liability for my company?',
        'which supplier do we owe the most',
        'what are our total assets, liabilities and equity',
        'show income and expense this year',
        'what were our expenses on 2026-03-03',
        'what is the balance of trade payables',
        'how much do we owe Acme Ltd',
        'profit this fiscal year vs last year',
        'net profit last month',
        'show me the subsidiary ledger balances',
    )

    #: Questions that sit right beside this tool's and belong to another.
    NOT_THIS_TOOL = {
        'payables ageing': 'query_erp_dataset',
        'what do we owe suppliers': 'query_erp_dataset',
        'accounts payable': 'query_erp_dataset',
        'who owes us money': 'query_erp_dataset',
        'profit margin': 'query_erp_dataset',
        'cash position': 'query_erp_dataset',
        'what is the balance of my casual leave': 'leave_balance',
        'what is the stock balance of cement': 'list_stock_balance',
    }

    def _first(self, question):
        chosen = router.select(all_specs(), question, MINIMAL)
        return chosen[0].name if chosen else None

    def test_the_target_questions_reach_it_first(self):
        wrong = {q: self._first(q) for q in self.QUESTIONS
                 if self._first(q) != 'query_ledger'}
        self.assertEqual(wrong, {})

    def test_it_does_not_take_its_neighbours_questions(self):
        wrong = {q: self._first(q) for q, expected in self.NOT_THIS_TOOL.items()
                 if self._first(q) != expected}
        self.assertEqual(wrong, {})

    def test_payroll_words_do_not_reach_it_at_all(self):
        """'income tax' and 'expenses' are payroll's words too."""
        for question in ('income tax deduction this month', 'my salary and expenses'):
            with self.subTest(question=question):
                names = [spec.name for spec in router.select(all_specs(), question, MINIMAL)]
                self.assertNotIn('query_ledger', names)

    def test_the_dataset_tool_points_ledger_questions_here(self):
        self.assertIn('use query_ledger', get_tool('query_erp_dataset').description)
