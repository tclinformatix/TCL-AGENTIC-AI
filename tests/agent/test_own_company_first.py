"""A person with several companies is answered for their own, unless they name another.

Before this, anything that needed one company -- payroll, a ledger -- was
answered "pick a company on the dashboard and ask again", and everything else
was answered with every company added together.
"""
from unittest import mock

from django.test import SimpleTestCase

from agent.budget import BUDGETS, Tier
from agent.tools.catalog import _company, datasets
from agent.tools.catalog.erp import analytics
from agent.tools.registry import ToolContext, get_tool
from agent.tools.results import Status
from authentication.access_client import AccessSnapshot

from .test_datasets_tool import ENVELOPE, PAYROLL_SUMMARY_ENVELOPE

OWN, OTHER = 4, 9
COMPANIES = (
    {'id': OWN, 'name': 'Tanvir Constructions Ltd'},
    {'id': OTHER, 'name': 'Madina Cement Industries'},
    {'id': 11, 'name': 'Madina Trading'},
)


def a_context(companies=COMPANIES, home=OWN):
    return ToolContext(
        user=None, user_token='token', conversation_id='c',
        company_reference_id=home, budget=BUDGETS[Tier.ADVANCED],
        access=AccessSnapshot(
            username='tanvir',
            permissions={'hr-dashboard': ['view'], 'payroll-reports': ['view']},
            companies=companies,
        ),
    )


class ChooseTests(SimpleTestCase):

    def test_their_own_company_when_none_is_named(self):
        choice, problem = _company.choose(a_context())
        self.assertIsNone(problem)
        self.assertEqual((choice.id, choice.own), (OWN, True))
        self.assertIn('Tanvir Constructions Ltd', choice.note)

    def test_another_company_when_it_is_named(self):
        choice, _ = _company.choose(a_context(), 'madina cement')
        self.assertEqual((choice.id, choice.own), (OTHER, False))

    def test_a_name_that_fits_two_companies_is_not_guessed(self):
        choice, problem = _company.choose(a_context(), 'Madina')
        self.assertIsNone(choice)
        self.assertEqual(problem.status, Status.INVALID)
        self.assertIn('Madina Cement Industries', problem.text)
        self.assertIn('Madina Trading', problem.text)

    def test_a_company_they_have_no_access_to_cannot_be_named(self):
        choice, problem = _company.choose(a_context(), 'Rahman Properties')
        self.assertIsNone(choice)
        self.assertIn('Tanvir Constructions Ltd', problem.text)

    def test_one_company_is_left_exactly_as_it_was(self):
        choice, problem = _company.choose(a_context(companies=COMPANIES[:1]))
        self.assertIsNone(problem)
        self.assertIsNone(choice.id)
        self.assertEqual(choice.note, '')

    def test_no_home_company_on_record_sends_nothing(self):
        choice, _ = _company.choose(a_context(home=None))
        self.assertIsNone(choice.id)


class HrmDatasetTests(SimpleTestCase):

    def _run(self, arguments, payload=ENVELOPE, context=None):
        with mock.patch.object(datasets, 'get', return_value=payload) as mocked, \
                mock.patch.object(datasets.reuse, 'find', return_value=None) as find:
            result = datasets.query_dataset(arguments, context or a_context())
        return result, mocked, find

    def test_payroll_is_asked_for_their_own_company(self):
        """The call that used to come back "pick a company on the dashboard"."""
        result, mocked, _ = self._run({'dataset': 'payroll_summary'}, PAYROLL_SUMMARY_ENVELOPE)

        self.assertEqual(mocked.call_args.args[2]['company'], OWN)
        self.assertEqual(result.status, Status.OK)
        self.assertIn("user's own company", result.note)

    def test_a_named_company_is_asked_for_instead(self):
        _, mocked, _ = self._run({'dataset': 'attendance_summary', 'company': 'Madina Cement Industries'})
        self.assertEqual(mocked.call_args.args[2]['company'], OTHER)

    def test_an_answer_about_one_company_is_not_reused_for_another(self):
        _, _, find = self._run({'dataset': 'attendance_summary', 'company': 'Madina Cement Industries'})
        self.assertEqual(find.call_args.args[2]['company_reference_id'], OTHER)

    def test_an_unknown_company_makes_no_call(self):
        result, mocked, _ = self._run({'dataset': 'attendance_summary', 'company': 'Nobody Ltd'})
        self.assertEqual(result.status, Status.INVALID)
        mocked.assert_not_called()

    def test_a_single_company_user_sends_no_company(self):
        _, mocked, _ = self._run({'dataset': 'attendance_summary'},
                                 context=a_context(companies=COMPANIES[:1]))
        self.assertNotIn('company', mocked.call_args.args[2])

    def test_the_model_is_told_when_to_fill_it(self):
        schema = get_tool('query_dataset').parameters['properties']['company']
        self.assertIn('explicitly names a company other than their own', schema['description'])


ERP_COMPANIES = [
    {'id': 'uuid-own', 'reference_id': str(OWN), 'name': 'Tanvir Constructions Ltd'},
    {'id': 'uuid-other', 'reference_id': str(OTHER), 'name': 'Madina Cement Industries'},
]


class ErpDatasetTests(SimpleTestCase):

    def _run(self, arguments, companies=ERP_COMPANIES):
        context = a_context()
        context.access = AccessSnapshot(username='tanvir', is_superuser=True, companies=COMPANIES)
        # What `_scope.companies_for` caches on the context after asking ERP.
        context._erp_companies = companies
        payload = {'data': {'needs_company': True, 'company_count': 2}}
        with mock.patch.object(analytics, 'get', return_value=payload) as mocked:
            result = analytics.query_erp_dataset(arguments, context)
        return result, mocked

    def test_their_own_company_by_default(self):
        _, mocked = self._run({'dataset': 'finance_cash_position'})
        self.assertEqual(mocked.call_args.args[2]['company_id'], 'uuid-own')

    def test_a_named_company_instead(self):
        _, mocked = self._run({'dataset': 'finance_cash_position', 'company': 'Madina Cement Industries'})
        self.assertEqual(mocked.call_args.args[2]['company_id'], 'uuid-other')

    def test_one_erp_company_sends_no_company(self):
        _, mocked = self._run({'dataset': 'finance_cash_position'}, companies=ERP_COMPANIES[:1])
        self.assertNotIn('company_id', mocked.call_args.args[2])


class ErpLedgerTests(SimpleTestCase):
    """`query_ledger` scopes the same way `query_erp_dataset` does."""

    def _run(self, arguments, companies=ERP_COMPANIES):
        from agent.tools.catalog.erp import ledger

        context = a_context()
        context.access = AccessSnapshot(username='tanvir', is_superuser=True, companies=COMPANIES)
        context._erp_companies = companies
        payload = {'data': {'needs_company': True, 'company_count': 2}}
        with mock.patch.object(ledger, 'get', return_value=payload) as mocked:
            result = ledger.query_ledger(arguments, context)
        return result, mocked

    def test_their_own_company_by_default(self):
        _, mocked = self._run({'view': 'position'})
        self.assertEqual(mocked.call_args.args[2]['company_id'], 'uuid-own')

    def test_a_named_company_instead(self):
        _, mocked = self._run({'view': 'party_balances', 'company': 'Madina Cement Industries'})
        self.assertEqual(mocked.call_args.args[2]['company_id'], 'uuid-other')

    def test_one_erp_company_sends_no_company(self):
        _, mocked = self._run({'view': 'position'}, companies=ERP_COMPANIES[:1])
        self.assertNotIn('company_id', mocked.call_args.args[2])


class CompaniesInThePromptTests(SimpleTestCase):
    """The assistant has to know the companies exist to be asked about one."""

    def test_a_multi_company_user_has_them_named_with_their_own_marked(self):
        from agent import prompts
        message = prompts.companies_message(a_context().access, OWN)
        self.assertIn('Tanvir Constructions Ltd (their own)', message.content)
        self.assertIn('Madina Cement Industries', message.content)
        self.assertIn('when a name fits more than one', message.content)

    def test_one_company_adds_nothing(self):
        from agent import prompts
        self.assertIsNone(
            prompts.companies_message(a_context(companies=COMPANIES[:1]).access, OWN))


class ProjectSearchTests(SimpleTestCase):
    """ERP matches substrings, so "Shanto SQA" misses "Shanto_SQA Project"."""

    ROWS = [
        {'project_name': 'Shanto_SQA Project', 'project_code': 'SHA0190', 'short_name': 'SSP'},
        {'project_name': 'Shanto Tower', 'project_code': 'SHT0191', 'short_name': 'ST'},
    ]

    def _search(self, term):
        from agent.tools.catalog.erp import _find
        asked = []

        def fetch(path, context, params):
            asked.append(params['search'])
            text = params['search'].lower()
            return {'projects': [r for r in self.ROWS if text in r['project_name'].lower()]}

        return _find.search_projects(a_context(), 'c', term, fetch=fetch), asked

    def test_separators_do_not_decide_a_match(self):
        found, asked = self._search('Shanto SQA')
        self.assertEqual([r['project_code'] for r in found], ['SHA0190'])
        self.assertEqual(asked[0], 'Shanto SQA')        # the exact text first

    def test_the_word_project_is_not_required_to_match(self):
        found, _ = self._search('the shanto sqa project')
        self.assertEqual([r['project_code'] for r in found], ['SHA0190'])

    def test_an_exact_match_is_not_widened(self):
        found, asked = self._search('Shanto Tower')
        self.assertEqual(len(found), 1)
        self.assertEqual(len(asked), 1)

    def test_nothing_like_it_is_still_nothing(self):
        found, _ = self._search('Padma Bridge')
        self.assertEqual(found, [])
