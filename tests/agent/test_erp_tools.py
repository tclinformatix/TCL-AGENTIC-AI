"""The ERP handlers, against the shapes ERP really returns.

These are the first tools in this service that talk to ERP rather than HRM, and
ERP answers differently: DRF pagination (`{'count', 'results'}`) where HRM uses
a named key, and a company id that is **ERP's own UUID** rather than the
integer HRM issues. Both are chances to produce a confident wrong answer rather
than an error -- the second especially, because a valid-but-wrong `company_id`
returns another business unit's projects, correctly formatted.

What is pinned here:

* every money figure is added up in **Python**, in Decimal, from what ERP
  returned -- never by the model and never in float;
* an unreadable response stays apart from an empty one;
* company ambiguity produces a question, not a guess -- and not a card, because
  nothing here writes.
"""
from decimal import Decimal
from unittest import mock

from django.test import SimpleTestCase

from agent.budget import BUDGETS, Tier
from agent.tools.catalog import _erp_http as http
from agent.tools.catalog.erp import _find, _scope, boq, budgets, projects
from agent.tools.registry import ToolContext
from agent.tools.results import Status
from authentication.access_client import AccessSnapshot

ADVANCED = BUDGETS[Tier.ADVANCED]

ONE_COMPANY = [{'id': 'erp-uuid-1', 'reference_id': '4', 'name': 'Tanvir Constructions Ltd'}]
TWO_COMPANIES = ONE_COMPANY + [
    {'id': 'erp-uuid-2', 'reference_id': '9', 'name': 'Tanvir Infrastructure Ltd'},
]


def a_context(**kwargs):
    kwargs.setdefault('user', None)
    kwargs.setdefault('user_token', 'token')
    kwargs.setdefault('conversation_id', 'c')
    kwargs.setdefault('company_reference_id', 4)
    kwargs.setdefault('budget', ADVANCED)
    kwargs.setdefault('access', AccessSnapshot(
        username='asha',
        permissions={'project': ['view'], 'boq-items': ['view']},
        companies=({'id': 4, 'name': 'Tanvir Constructions Ltd'},),
    ))
    return ToolContext(**kwargs)


def with_companies(module, companies, payload):
    """Stub the company lookup and the one list call the handler then makes."""
    return (
        mock.patch.object(_scope, 'companies_for', return_value=companies),
        mock.patch.object(module, 'get', return_value=payload),
    )


class CompanyResolutionTests(SimpleTestCase):
    """ERP's company id is a UUID; HRM's is an integer. `reference_id` bridges."""

    def test_one_company_needs_no_disambiguation(self):
        with mock.patch.object(_scope, 'companies_for', return_value=ONE_COMPANY):
            self.assertEqual(_scope.resolve_company(a_context()), 'erp-uuid-1')

    def test_several_companies_are_settled_by_the_hrm_reference_id(self):
        with mock.patch.object(_scope, 'companies_for', return_value=TWO_COMPANIES):
            self.assertEqual(
                _scope.resolve_company(a_context(company_reference_id=9)),
                'erp-uuid-2',
            )

    def test_a_name_the_user_said_beats_the_reference_id(self):
        """The user just told us. That outranks what HRM thinks they are
        working in, which is only ever a tie-break."""
        with mock.patch.object(_scope, 'companies_for', return_value=TWO_COMPANIES):
            self.assertEqual(
                _scope.resolve_company(a_context(company_reference_id=4),
                                       wanted='Infrastructure'),
                'erp-uuid-2',
            )

    def test_two_partial_matches_stay_ambiguous(self):
        """"Tanvir" matches both. Picking the first is exactly the failure this
        resolution exists to prevent."""
        with mock.patch.object(_scope, 'companies_for', return_value=TWO_COMPANIES):
            with self.assertRaises(_scope.CompanyAmbiguous):
                _scope.resolve_company(
                    a_context(company_reference_id=None), wanted='Tanvir',
                )

    def test_ambiguity_is_a_question_not_a_card(self):
        """`proposed()` would mark the turn mutating and send a read down the
        write-confirmation path. A read asks in prose instead."""
        result = _scope.company_problem(_scope.CompanyAmbiguous(TWO_COMPANIES))
        self.assertEqual(result.status, Status.INVALID)
        self.assertIsNone(result.interaction)
        self.assertFalse(result.mutating)
        self.assertIn('Tanvir Infrastructure Ltd', result.text)

    def test_an_outage_is_unavailable_not_denied(self):
        result = _scope.company_problem(_scope.CompanyUnavailable('boom'))
        self.assertEqual(result.status, Status.UNAVAILABLE)


class FindProjectTests(SimpleTestCase):

    def _run(self, payload, arguments=None, companies=ONE_COMPANY):
        scope_patch, get_patch = with_companies(projects, companies, payload)
        with scope_patch, get_patch:
            return projects.find_project(arguments or {}, a_context())

    def test_reads_drf_pagination(self):
        result = self._run({'count': 1, 'results': [
            {'project_code': 'TP-abc-1', 'project_name': 'Purbachal Bridge',
             'project_type_name': 'Infrastructure', 'works_count': 2,
             'project_value': '257317181.50'},
        ]})
        self.assertEqual(result.status, Status.OK)
        self.assertIn('TP-abc-1', result.text)
        self.assertIn('Purbachal Bridge', result.text)

    def test_money_is_grouped_not_raw(self):
        """A person reads 257,317,181.50. `257317181.50` in a chat bubble is a
        figure nobody can check at a glance."""
        result = self._run({'count': 1, 'results': [
            {'project_code': 'TP-abc-1', 'project_name': 'Bridge',
             'project_value': '257317181.5'},
        ]})
        self.assertIn('257,317,181.50', result.text)

    def test_no_projects_is_empty_not_unavailable(self):
        result = self._run({'count': 0, 'results': []})
        self.assertEqual(result.status, Status.EMPTY)

    def test_an_unreadable_response_is_unavailable_not_empty(self):
        """"You have no projects" and "I could not read your projects" are
        opposite statements."""
        result = self._run({'unexpected': 'shape'})
        self.assertEqual(result.status, Status.UNAVAILABLE)

    def test_deep_links_carry_company_id(self):
        """Without it the page re-resolves the company over the network before
        it can render -- a slow link, which is the kind nobody reports."""
        result = self._run({'count': 1, 'results': [
            {'project_code': 'TP-abc-1', 'project_name': 'Bridge'},
        ]})
        hrefs = [ref['href'] for ref in result.references]
        self.assertTrue(
            any('company_id=erp-uuid-1' in href for href in hrefs), hrefs,
        )


#: What `fetch-projects` answers when the user's words are looked up. A
#: project is named however the person says it -- name, short name or code --
#: and resolved to the code ERP knows it by before anything else is asked.
ONE_PROJECT = {'projects': [
    {'project_code': 'TP-abc-1', 'project_name': 'Tanvir Purbachal Bridge',
     'short_name': 'TPB'},
]}
TWO_PROJECTS = {'projects': ONE_PROJECT['projects'] + [
    {'project_code': 'TP-abc-2', 'project_name': 'Tanvir Padma Bridge',
     'short_name': 'TPDB'},
]}


class ProjectWorksTests(SimpleTestCase):

    def _run(self, payload, arguments=None, projects_payload=None):
        scope_patch, get_patch = with_companies(projects, ONE_COMPANY, payload)
        with scope_patch, get_patch:
            with mock.patch.object(
                    _find, 'get',
                    return_value=projects_payload or ONE_PROJECT):
                return projects.project_works(
                    arguments or {'project': 'purbachal'}, a_context(),
                )

    def test_a_missing_project_is_invalid_not_a_blind_call(self):
        with mock.patch.object(_scope, 'companies_for', return_value=ONE_COMPANY):
            result = projects.project_works({}, a_context())
        self.assertEqual(result.status, Status.INVALID)

    def test_the_project_may_be_named_however_the_user_said_it(self):
        """A name, a short name or a code all reach the same project. Making
        somebody quote a generated code back at the assistant is what makes it
        slower than the screen it saves a trip to."""
        for said in ('Tanvir Purbachal Bridge', 'TPB', 'TP-abc-1', 'purbachal'):
            with self.subTest(said=said):
                result = self._run({'count': 0, 'results': []},
                                   {'project': said})
                self.assertIn(result.status, (Status.OK, Status.EMPTY))

    def test_an_ambiguous_name_asks_rather_than_picking_one(self):
        """Two projects match "Tanvir". Picking the first is how a work ends
        up on the wrong project and nobody notices until the BOQ is on it."""
        result = self._run({'count': 0, 'results': []}, {'project': 'Tanvir'},
                           projects_payload=TWO_PROJECTS)
        self.assertEqual(result.status, Status.INVALID)
        self.assertIn('TP-abc-1', result.note)
        self.assertIn('TP-abc-2', result.note)

    def test_an_exact_name_is_not_ambiguous_merely_because_a_longer_one_exists(self):
        result = self._run({'count': 0, 'results': []},
                           {'project': 'Tanvir Padma Bridge'},
                           projects_payload=TWO_PROJECTS)
        self.assertIn(result.status, (Status.OK, Status.EMPTY))

    def test_the_works_call_names_the_parameter_erp_actually_reads(self):
        """`fetch-project-works` reads `project`, and ignores anything else
        without complaining -- so the wrong name returns every work in the
        company rather than an error. Found live: "203 works under Claude E2E
        Test Bridge", listing four other projects' works, formatted perfectly.

        The BOQ endpoints beside it really do take `project_code`, which is
        exactly why this was easy to get wrong and worth pinning."""
        scope_patch, get_patch = with_companies(
            projects, ONE_COMPANY, {'count': 0, 'results': []})
        with scope_patch, get_patch as got:
            with mock.patch.object(_find, 'get', return_value=ONE_PROJECT):
                projects.project_works({'project': 'purbachal'}, a_context())

        params = got.call_args[0][2]
        self.assertEqual(params['project'], 'TP-abc-1')
        self.assertNotIn('project_code', params)

    def test_says_whether_each_work_already_has_a_boq(self):
        """One BOQ header per work is a database constraint, so this is the
        difference between creating one and adding to one."""
        result = self._run({'count': 2, 'results': [
            {'project_work_id': 'TP-1', 'project_work_name': 'Foundation',
             'project_work_status': 'pending', 'boq_header_pk': 7},
            {'project_work_id': 'TP-2', 'project_work_name': 'Superstructure',
             'project_work_status': 'pending', 'boq_header_pk': None},
        ]})
        self.assertIn('has a BOQ', result.text)
        self.assertIn('no BOQ yet', result.text)


class BOQSummaryTests(SimpleTestCase):

    def _lines(self, rows_payload, arguments=None):
        scope_patch, get_patch = with_companies(boq, ONE_COMPANY, rows_payload)
        with scope_patch, get_patch:
            return boq.boq_summary(
                arguments or {'boq_code': 'BOQH-2609-0001'}, a_context(),
            )

    def test_the_total_is_added_up_in_python(self):
        """Three real lines from the Purbachal BOQ. A model asked to add these
        would usually be right, and "usually" is not a property anyone wants in
        a figure that goes into a tender."""
        result = self._lines({'count': 3, 'results': [
            {'item_name': 'Boring 800mm', 'quantity': '873.34',
             'rate': '4728.82', 'estimated_cost': '4129867.66',
             'unit_symbol': 'm', 'reference_to_client_BOQ': '4.07.01.03.02'},
            {'item_name': 'Boring 1000mm', 'quantity': '1210.69',
             'rate': '7604.17', 'estimated_cost': '9206315.39',
             'unit_symbol': 'm', 'reference_to_client_BOQ': '4.07.01.03.04'},
            {'item_name': 'RCC pile concrete', 'quantity': '1235.87',
             'rate': '17430.89', 'estimated_cost': '21542251.65',
             'unit_symbol': 'Cum', 'reference_to_client_BOQ': '4.07.05'},
        ]})
        self.assertEqual(result.status, Status.OK)
        # 4,129,867.66 + 9,206,315.39 + 21,542,251.65
        self.assertIn('34,878,434.70', result.text)

    def test_lines_without_a_rate_are_excluded_and_said_so(self):
        """A BOQ arriving unpriced is normal -- the client has not priced it.
        Silently treating a missing rate as zero would make the total look
        real."""
        result = self._lines({'count': 2, 'results': [
            {'item_name': 'Priced', 'quantity': '10', 'rate': '100',
             'estimated_cost': '1000', 'unit_symbol': 'm'},
            {'item_name': 'Unpriced', 'quantity': '5', 'rate': None,
             'estimated_cost': None, 'unit_symbol': 'm'},
        ]})
        self.assertIn('1,000.00', result.text)
        self.assertIn('1 of those line(s) have no rate', result.text)

    def test_estimated_cost_is_derived_when_absent(self):
        result = self._lines({'count': 1, 'results': [
            {'item_name': 'Derived', 'quantity': '3', 'rate': '7',
             'estimated_cost': None, 'unit_symbol': 'm'},
        ]})
        self.assertIn('21.00', result.text)

    def test_nothing_to_look_up_is_invalid(self):
        with mock.patch.object(_scope, 'companies_for', return_value=ONE_COMPANY):
            result = boq.boq_summary({}, a_context())
        self.assertEqual(result.status, Status.INVALID)


class BudgetStatusTests(SimpleTestCase):

    def _run(self, payload, arguments=None):
        scope_patch, get_patch = with_companies(budgets, ONE_COMPANY, payload)
        with scope_patch, get_patch:
            return budgets.budget_status(
                arguments or {'budget_id': 'bud-1'}, a_context(),
            )

    def test_planned_total_and_mix_are_computed_in_python(self):
        result = self._run({'count': 2, 'results': [
            {'boq_item': 'Cement OPC 42.5N', 'boq_item_type': 'raw_material',
             'planned_quantity': '400', 'planned_rate': '11.50',
             'planned_cost': '4600.00', 'unit': 'KG',
             'consumption': '0', 'committed_quantity': '0',
             'boq_budgeting_header_title': 'Pile concrete',
             'boq_budgeting_header_version': '1'},
            {'boq_item': 'Mason', 'boq_item_type': 'service',
             'planned_quantity': '10', 'planned_rate': '800.00',
             'planned_cost': '8000.00', 'unit': 'Day',
             'consumption': '0', 'committed_quantity': '0',
             'boq_budgeting_header_title': 'Pile concrete',
             'boq_budgeting_header_version': '1'},
        ]})
        self.assertEqual(result.status, Status.OK)
        self.assertIn('12,600.00', result.text)
        self.assertIn('4,600.00 raw material', result.text)
        self.assertIn('8,000.00 service', result.text)

    def test_consumption_is_not_added_to_committed(self):
        """ERP's own serializer defines `open_commitment = committed -
        consumption`. Adding them would double-count everything issued, and the
        result would still look like a plausible number."""
        result = self._run({'count': 1, 'results': [
            {'boq_item': 'Cement', 'boq_item_type': 'raw_material',
             'planned_quantity': '400', 'planned_rate': '10',
             'planned_cost': '4000.00', 'unit': 'KG',
             'consumption': '100', 'committed_quantity': '250',
             'boq_budgeting_header_title': 'X', 'boq_budgeting_header_version': '1'},
        ]})
        self.assertIn('Committed so far 2,500.00', result.text)
        self.assertIn('1,000.00 has actually been issued', result.text)
        self.assertIn('already includes', result.note)

    def test_an_empty_budget_is_empty_not_unavailable(self):
        result = self._run({'count': 0, 'results': []})
        self.assertEqual(result.status, Status.EMPTY)

    def test_nothing_to_look_up_is_invalid(self):
        with mock.patch.object(_scope, 'companies_for', return_value=ONE_COMPANY):
            result = budgets.budget_status({}, a_context())
        self.assertEqual(result.status, Status.INVALID)


class TheShapesERPActuallyAnswersInTests(SimpleTestCase):
    """`rows()` is where knowledge of ERP's response shapes lives.

    It has to be one place. The paged-envelope case below was missing here and
    hand-unwrapped in `erp/create.py::_options` instead, so the one caller that
    did not go through `_options` -- the BOQ review screen's work list -- read a
    perfectly good list as unreadable and told people their project had no
    works.
    """

    def test_a_bare_list(self):
        self.assertEqual(http.rows([{'a': 1}], 'things'), [{'a': 1}])

    def test_drf_pagination(self):
        self.assertEqual(http.rows({'results': [{'a': 1}]}, 'things'), [{'a': 1}])

    def test_a_named_key(self):
        self.assertEqual(http.rows({'things': [{'a': 1}]}, 'things'), [{'a': 1}])

    def test_a_named_key_inside_data(self):
        self.assertEqual(http.rows({'data': {'things': [{'a': 1}]}}, 'things'),
                         [{'a': 1}])

    def test_a_named_key_holding_a_paged_envelope(self):
        """What every `.../utils/` endpoint answers in — `MetadataBuilder`."""
        self.assertEqual(
            http.rows({'things': {'count': 1, 'next': None,
                                  'results': [{'a': 1}]}}, 'things'),
            [{'a': 1}],
        )

    def test_an_envelope_inside_data_too(self):
        self.assertEqual(
            http.rows({'data': {'things': {'count': 0, 'results': []}}}, 'things'),
            [],
        )

    def test_an_empty_envelope_is_an_answer_not_a_failure(self):
        """"This project has no works" and "ERP is unreadable" are opposite
        sentences, and collapsing them tells somebody the wrong one."""
        self.assertEqual(
            http.rows({'things': {'count': 0, 'next': None, 'results': []}},
                      'things'),
            [],
        )

    def test_a_shape_with_no_list_anywhere_is_unreadable(self):
        self.assertIsNone(http.rows({'unexpected': 'shape'}, 'things'))

    def test_the_first_matching_key_wins(self):
        found = http.rows({'boq_header': [{'a': 1}]}, 'boq_headers', 'boq_header')
        self.assertEqual(found, [{'a': 1}])
