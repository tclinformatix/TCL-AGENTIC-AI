"""Tools send only the filters the backend reads -- see :mod:`.endpoints`."""
import re
from pathlib import Path
from unittest import mock, skipUnless

from django.test import SimpleTestCase

from agent.tools.catalog import _people, leave_hr, locations
from agent.tools.catalog.erp import (_find, _scope, boq, budget_build,
                                     budget_items, budgets, catalogue, create,
                                     projects)

from ..agent.test_erp_tools import ONE_COMPANY
from ..agent.test_hr_requests import a_context as hr_context
from ..agent.test_erp_tools import a_context as erp_context
from .endpoints import ENDPOINTS, accepted

#: The sibling repositories, when this one is checked out beside them (a
#: developer machine). In CI each repository is alone and the source check is
#: skipped; the tool-side check still runs.
WORKSPACE = Path(__file__).resolve().parents[3]


class Recorder:
    """A stand-in for a tool module's ``get`` that checks every call."""

    def __init__(self, test):
        self.test = test
        self.calls = []

    def __call__(self, path, context, params=None, **kwargs):
        params = dict(params or {})
        self.calls.append((path, params))
        allowed = accepted(path)
        self.test.assertIsNotNone(
            allowed, f'{path} is not in tests/contracts/endpoints.py. Add it, '
                     f'from the backend source, before a tool calls it.')
        unknown = sorted(set(params) - allowed)
        self.test.assertFalse(
            unknown,
            f'{path} was sent {unknown}, which the backend does not read. A '
            f'filter it ignores returns every row in the company.',
        )
        return self.answer(path, params)

    @staticmethod
    def answer(path, params):
        """Just enough of each response for the tool to keep going."""
        line = {'id': 77, 'code': 'BOQI-PB2-0926-0009', 'item_name': 'Wall',
                'description': 'Wall', 'quantity': '1', 'rate': '1',
                'estimated_cost': '1.00', 'boq_header_code': 'BOQH-2609-0001',
                'boq_budgeting_header_pk': 'hdr-1'}
        if 'fetch-company-boq-header-line-items' in path or \
                'fetch-boq-header-line-items' in path:
            return {'count': 1, 'results': [line]}
        if 'fetch-projects' in path:
            return {'count': 1, 'results': [{
                'project_code': 'PB2', 'project_name': 'Purbachal Bridge'}]}
        if path.endswith('/item/search/'):
            return {'count': 1, 'truncated': False, 'results': [{
                'id': 'i1', 'sku': 'BRK-001', 'name': 'Picket brick',
                'base_uom': 'Nos', 'sub_category': 'Bricks', 'is_service': False}]}
        if path.endswith('/item/utils/'):
            return {'uom': [{'id': 1, 'name': 'Number', 'symbol': 'Nos'}]}
        if 'boq-header-line-items/utils/' in path:
            return {
                'boq_header': {'count': 1, 'results': [{'pk': 1, 'title': 'B'}]},
                'uom': {'count': 1, 'results': [{'id': 1, 'symbol': 'Nos'}]},
                'work_breakdown': {'count': 1, 'results': [{
                    'id': 11, 'code': 'WB-011', 'name': 'Brick work',
                    'work_type__work_type': 'Civil'}]},
            }
        if path.endswith('/project/utils/'):
            return {'project_works': {'count': 1, 'results': [{
                'project_work_id': 'PW-1', 'project_work_name': 'Piling'}]}}
        if 'fetch-sub-categories' in path:
            return {'count': 1, 'results': [{
                'id': 5, 'name': 'Bricks', 'category_name': 'Masonry'}]}
        if 'eligible-leave-policies' in path:
            return {'leave': [{'id': 7, 'leave_type': 'Casual Leave'}]}
        if 'fetch-employees' in path:
            return {'count': 1, 'results': [{
                'employee_id': 'TCL10104', 'employee_full_name': 'Rahim Uddin'}]}
        return {'count': 0, 'results': []}


class ToolsSendOnlyWhatIsReadTests(SimpleTestCase):

    def _erp(self, run, *modules):
        recorder = Recorder(self)
        patches = [mock.patch.object(_scope, 'companies_for', return_value=ONE_COMPANY)]
        patches += [mock.patch.object(module, 'get', recorder) for module in modules]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        run(erp_context())
        self.assertTrue(recorder.calls, 'the tool made no call to check')
        return recorder

    def test_boq_summary(self):
        self._erp(lambda c: boq.boq_summary({'boq_code': 'BOQH-2609-0001'}, c), boq)
        self._erp(lambda c: boq.boq_summary({'boq_code': 'BOQI-PB2-0926-0009'}, c), boq)
        self._erp(lambda c: boq.boq_summary({'project': 'PB2'}, c), boq, _find)

    def test_budget_status_every_way_in(self):
        """The '895 budget items' call is the first of these."""
        self._erp(lambda c: budgets.budget_status({'boq_code': 'BOQH-2609-0001'}, c), budgets)
        self._erp(lambda c: budgets.budget_status({'project_code': 'PB2'}, c), budgets)
        self._erp(lambda c: budgets.budget_status({'budget_id': 'hdr-1'}, c), budgets)
        self._erp(lambda c: budgets.budget_status(
            {'boq_item_code': 'BOQI-PB2-0926-0009'}, c), budgets)

    def test_projects_and_works(self):
        self._erp(lambda c: projects.find_project({'search': 'bridge'}, c), projects)
        self._erp(lambda c: projects.project_works({'project': 'PB2'}, c),
                  projects, _find)

    def test_create_cards_read_erps_lists(self):
        self._erp(lambda c: create.create_boq_header_preview(
            {'project': 'PB2', 'title': 'Foundation'}, c), create, _find)
        self._erp(lambda c: create.create_boq_item_preview(
            {'project': 'PB2', 'item_name': 'Brick wall', 'quantity': '1'}, c),
            create, _find)

    def test_catalogue_and_budget_items(self):
        self._erp(lambda c: catalogue.search_catalogue_items({'query': 'brick'}, c),
                  catalogue)
        self._erp(lambda c: catalogue.create_catalogue_item_preview(
            {'name': 'Picket brick'}, c), catalogue)
        self._erp(lambda c: catalogue.update_catalogue_item_preview(
            {'item': 'BRK-001'}, c), catalogue)
        self._erp(lambda c: budget_items.add_budget_item_preview(
            {'item_reference': 'BOQI-PB2-0926-0009', 'item': 'picket brick',
             'quantity': '1', 'rate': '1'}, c), catalogue, budget_build)

    def test_hr_tools(self):
        recorder = Recorder(self)
        for module in (leave_hr, _people, locations):
            patch = mock.patch.object(module, 'get', recorder)
            patch.start()
            self.addCleanup(patch.stop)

        leave_hr.employee_leave_balance({'employee': 'Rahim'}, hr_context())
        leave_hr.employee_leave_balance({'employee': 'TCL10104'}, hr_context())
        leave_hr.team_leave_requests({'status': 'pending', 'employee': 'Rahim'},
                                     hr_context())
        leave_hr.apply_leave_for_employee_preview(
            {'employee': 'Rahim', 'start_date': '2026-10-05',
             'leave_type': 'casual'}, hr_context())
        locations.list_locations({}, hr_context(locations_=(), superuser=True))

        called = {path for path, _params in recorder.calls}
        for expected in ('/api/employee/employee/fetch-employees/',
                         '/api/service_leave_management/employee-leave-balances/fetch/',
                         '/api/service_leave_management/leave-management/fetch/',
                         '/api/business_company/company-location/fetch-all/'):
            self.assertIn(expected, called)


def _reads(source, name):
    """Does this source read ``name`` from the query string?"""
    return re.search(
        r"query_params\.get(?:list)?\(\s*['\"]" + re.escape(name) + r"['\"]", source,
    ) is not None or re.search(
        r"first_param\([^)]*['\"]" + re.escape(name) + r"['\"]", source, re.DOTALL,
    ) is not None


class BackendStillReadsTheseTests(SimpleTestCase):
    """The other half: the contract itself, checked against the backends."""

    def _check(self, repo):
        root = WORKSPACE / repo
        for path, entry in ENDPOINTS.items():
            if entry['repo'] != repo:
                continue
            with self.subTest(endpoint=path):
                source = ''
                for relative in entry['source']:
                    file = root / relative
                    self.assertTrue(file.exists(), f'{relative} is gone from {repo}')
                    source += file.read_text()
                for name in sorted(entry['params'] | entry.get('aliases', set())):
                    self.assertTrue(
                        _reads(source, name),
                        f'{repo} no longer reads `{name}` on {path}. A tool '
                        f'still sending it will get every row back.',
                    )

    @skipUnless((WORKSPACE / 'TCL ERP API').is_dir(), 'ERP is not checked out beside this repo')
    def test_erp_still_reads_these(self):
        self._check('TCL ERP API')

    @skipUnless((WORKSPACE / 'TCL HRM API').is_dir(), 'HRM is not checked out beside this repo')
    def test_hrm_still_reads_these(self):
        self._check('TCL HRM API')
