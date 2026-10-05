"""Inventory and requisition answers that must equal the screen's.

Four wrong answers users were actually given, pinned:

* **"I couldn't narrow this to the JS.R warehouse"** -- the stock tool had no
  warehouse argument, so the name was dropped and the company total came back.
* **The company's item total was a search page** -- `search_catalogue_items`
  reports at most 40 active items, and was read back as the catalogue size.
* **"How many stock transfer entries"** was answered from stock movements:
  there was no transfer list tool.
* **"I can't create a materials issue"** -- there was no tool.

And one that had not been noticed yet: every inventory and requisition list
paginates as ``{pagination: {total_count}}`` with no ``count``, so
`fetch_all` read their first page as the whole list.
"""
from datetime import date, timedelta
from unittest import mock

from django.test import SimpleTestCase

from agent.interactions import Kind, Stage
from agent.tools.catalog import _erp_http as http
from agent.tools.catalog.erp import _find, _scope, _warehouse, analytics, catalogue, inventory
from agent.tools.registry import Confirm, ToolContext, get_tool
from agent.tools.results import Status
from authentication.access_client import AccessSnapshot

from .test_erp_tools import ADVANCED, ONE_COMPANY, TWO_COMPANIES

#: Shaped like Tanvir Constructions' real list: "JS.R" is a warehouse's
#: *name* -- its code is the generated WH-695 -- and "Jashore Airport" sits
#: beside it, so a careless partial match on "JS" would be wrong.
WAREHOUSES = {'warehouses': [
    {'id': 'wh-jsr', 'code': 'WH-695', 'name': 'JS.R'},
    {'id': 'wh-jsa', 'code': 'WH-003', 'name': 'Jashore Airport'},
    {'id': 'wh-ctg', 'code': 'WH-001', 'name': 'Chattogram Central'},
    {'id': 'wh-ctg2', 'code': 'WH-002', 'name': 'Chattogram Yard'},
]}


def a_context(**permissions):
    return ToolContext(
        user=None, user_token='token', conversation_id='c',
        company_reference_id=4, budget=ADVANCED,
        access=AccessSnapshot(
            username='asha',
            permissions=permissions or {'stock-analytics': ['view']},
            companies=({'id': 4, 'name': 'Tanvir Constructions Ltd'},),
        ),
    )


def custom_page(all_rows, page_size=100, extra=None):
    """ERP's `CustomPageNumberPagination`: no `count`, a `pagination` block."""
    calls = []

    def fetch(path, context, params=None, **kwargs):
        params = dict(params or {})
        calls.append((path, params))
        size = min(int(params.get('page_size') or 10), page_size)
        page = int(params.get('page') or 1)
        start = (page - 1) * size
        payload = {
            'pagination': {'current_page': page, 'page_size': size,
                           'total_count': len(all_rows),
                           'total_pages': -(-len(all_rows) // size)},
            'results': all_rows[start:start + size],
        }
        payload.update(extra or {})
        return payload

    fetch.calls = calls
    return fetch


class CompanyStub(SimpleTestCase):
    """One company; warehouse list answered from `WAREHOUSES`."""

    def setUp(self):
        for patch in (
            mock.patch.object(_scope, 'companies_for', return_value=ONE_COMPANY),
            mock.patch.object(_warehouse, 'get', return_value=WAREHOUSES),
        ):
            patch.start()
            self.addCleanup(patch.stop)


# ---------------------------------------------------------------------------

class BothPaginationShapesTests(SimpleTestCase):

    def test_the_inventory_shape_is_read_for_its_total(self):
        payload = {'pagination': {'total_count': 240}, 'results': [{}] * 10}
        self.assertEqual(http.total_count(payload, payload['results']), 240)

    def test_the_drf_shape_still_wins_when_present(self):
        payload = {'count': 7, 'results': [{}]}
        self.assertEqual(http.total_count(payload, payload['results']), 7)

    def test_fetch_all_reads_past_the_first_page_of_the_inventory_shape(self):
        fetch = custom_page([{'n': n} for n in range(240)])
        found, total, truncated = http.fetch_all('/x/', None, {}, fetch=fetch)
        self.assertEqual((len(found), total, truncated), (240, 240, False))
        self.assertEqual(len(fetch.calls), 3)


class WarehouseResolutionTests(SimpleTestCase):

    def resolve(self, wanted, listing=WAREHOUSES):
        context = a_context()
        with mock.patch.object(_warehouse, 'get', return_value=listing) as get:
            found = _warehouse.resolve_warehouse(context, 'erp-uuid-1', wanted)
        get.assert_called_once_with(_warehouse.BALANCE_UTILS, context,
                                    {'company_id': 'erp-uuid-1'})
        return found

    def test_the_name_as_typed(self):
        self.assertEqual(self.resolve('JS.R')['id'], 'wh-jsr')

    def test_the_name_without_its_punctuation_or_case(self):
        for said in ('jsr', 'JS R', 'js-r', 'Js.r'):
            with self.subTest(said=said):
                self.assertEqual(self.resolve(said)['id'], 'wh-jsr')

    def test_the_code(self):
        self.assertEqual(self.resolve('WH-695')['id'], 'wh-jsr')
        self.assertEqual(self.resolve('wh 003')['id'], 'wh-jsa')

    def test_a_single_partial_match(self):
        self.assertEqual(self.resolve('Jashore')['id'], 'wh-jsa')

    def test_two_partial_matches_are_asked_about_not_guessed(self):
        with self.assertRaises(_warehouse.WarehouseProblem) as raised:
            self.resolve('Chattogram')
        self.assertIn('matches 2 warehouses', raised.exception.message)
        self.assertIn('WH-001 - Chattogram Central', raised.exception.note)
        self.assertIn('Do NOT pick one', raised.exception.note)

    def test_no_match_is_said_and_forbids_the_company_total(self):
        with self.assertRaises(_warehouse.WarehouseProblem) as raised:
            self.resolve('Dhaka')
        self.assertIn('No warehouse', raised.exception.message)
        self.assertIn('Do NOT give a company-wide figure', raised.exception.note)

    def test_an_unreadable_list_is_unavailable_not_absent(self):
        with self.assertRaises(_warehouse.WarehouseProblem) as raised:
            self.resolve('JS.R', listing='nonsense')
        self.assertTrue(raised.exception.unavailable)

    def test_the_list_is_read_once_per_turn(self):
        context = a_context()
        with mock.patch.object(_warehouse, 'get', return_value=WAREHOUSES) as get:
            _warehouse.resolve_warehouse(context, 'erp-uuid-1', 'JS.R')
            _warehouse.resolve_warehouse(context, 'erp-uuid-1', 'WH-001')
        self.assertEqual(get.call_count, 1)


class StockInOneWarehouseTests(CompanyStub):
    """The first reported answer: the JS.R question, both ways it can be asked."""

    SUMMARY = {'service': 'erp', 'data': {
        'needs_company': False, 'has_scope': True, 'as_of': '2026-10-05',
        'position': {'value': '1250000.00', 'items': 14, 'lines': 16,
                     'held_value': '0.00', 'held_lines': 0},
        'by_warehouse': {'top': [{'id': 'wh-jsr', 'label': 'JS.R',
                                  'code': 'WH-695', 'value': '1250000.00', 'items': 14}]},
        'shortage': {'available': False},
    }}

    def test_the_analytics_summary_is_narrowed_to_the_warehouse(self):
        with mock.patch.object(analytics, 'get', return_value=self.SUMMARY) as get:
            result = analytics.query_erp_dataset(
                {'dataset': 'inventory_summary', 'warehouse': 'JS.R'}, a_context())
        self.assertEqual(result.status, Status.OK)
        params = get.call_args.args[2]
        self.assertEqual(params['warehouse'], 'wh-jsr')
        self.assertEqual(params['dataset'], 'inventory.summary')
        self.assertIn('1,250,000.00', result.text)
        self.assertIn('WH-695 - JS.R warehouse only', result.note)

    def test_an_unknown_warehouse_is_refused_not_widened(self):
        with mock.patch.object(analytics, 'get') as get:
            result = analytics.query_erp_dataset(
                {'dataset': 'inventory_summary', 'warehouse': 'Dhaka'}, a_context())
        self.assertEqual(result.status, Status.INVALID)
        get.assert_not_called()

    def test_a_warehouse_on_a_finance_dataset_is_said_not_silently_ignored(self):
        payload = {'service': 'erp', 'data': {'total': 0, 'groups': [],
                                               'by_severity': {}}}
        context = a_context(**{'accounting-reports': ['view']})
        with mock.patch.object(analytics, 'get', return_value=payload) as get:
            result = analytics.query_erp_dataset(
                {'dataset': 'finance_alerts', 'warehouse': 'JS.R'}, context)
        self.assertNotIn('warehouse', get.call_args.args[2])
        self.assertIn('cannot be narrowed to one warehouse', result.note)

    def test_across_warehouses_the_ranking_is_in_the_text(self):
        summary = {'service': 'erp', 'data': {
            **self.SUMMARY['data'],
            'by_warehouse': {'top': [
                {'label': 'JS.R', 'code': 'WH-695', 'value': '900.00', 'items': 3},
                {'label': 'Chattogram Central', 'code': 'WH-001', 'value': '100.00', 'items': 1},
            ]},
        }}
        with mock.patch.object(analytics, 'get', return_value=summary):
            result = analytics.query_erp_dataset({'dataset': 'inventory_summary'},
                                                 a_context())
        self.assertIn('By warehouse, largest first', result.text)
        self.assertIn('WH-695 - JS.R: 900.00 (3 item(s))', result.text)

    def test_the_stock_balance_adds_buckets_up_per_item(self):
        balance = [
            {'item_sku': 'CEM-1', 'item_name': 'Cement', 'quantity': '100.000',
             'available_to_promise': '80.000', 'total_value': '50000.00'},
            {'item_sku': 'CEM-1', 'item_name': 'Cement', 'quantity': '20.000',
             'available_to_promise': '20.000', 'total_value': '10000.00'},
            {'item_sku': 'ROD-1', 'item_name': 'Rod', 'quantity': '5.000',
             'available_to_promise': '5.000', 'total_value': '7000.50'},
        ]
        fetch = custom_page(balance)
        with mock.patch.object(inventory, 'get', fetch):
            result = inventory.list_stock_balance({'warehouse': 'jsr'},
                                                  a_context())
        self.assertEqual(result.status, Status.OK)
        path, params = fetch.calls[0]
        self.assertEqual(path, inventory.STOCK_BALANCE)
        self.assertEqual(params['warehouse'], 'wh-jsr')
        self.assertEqual(params['has_stock'], 'true')
        self.assertEqual(params['company_id'], 'erp-uuid-1')
        self.assertIn('67,000.50 across 2 item(s) and 3 stock line(s)', result.text)
        self.assertIn('Cement [CEM-1]: qty 120.000', result.text)


class ItemCountTests(CompanyStub):
    """The second: the item total is the Items page's, not a search page."""

    def test_the_total_is_erps_count_with_only_the_company_sent(self):
        payload = {'count': 1316, 'results': [{'name': 'Cement', 'sku': 'CEM-1'}] * 20}
        with mock.patch.object(inventory, 'get', return_value=payload) as get:
            result = inventory.list_items({}, a_context())
        self.assertEqual(get.call_args.args[2],
                         {'company_id': 'erp-uuid-1', 'page_size': inventory.SHOWN})
        self.assertIn('1316 items in total', result.text)
        self.assertEqual(result.data['total'], 1316)

    def test_the_company_the_user_named_is_the_one_counted(self):
        payload = {'count': 3, 'results': []}
        with mock.patch.object(_scope, 'companies_for', return_value=TWO_COMPANIES), \
                mock.patch.object(inventory, 'get', return_value=payload) as get:
            inventory.list_items({'company': 'Tanvir Infrastructure Ltd'}, a_context())
        self.assertEqual(get.call_args.args[2]['company_id'], 'erp-uuid-2')

    def test_a_type_is_sent_as_erps_flag(self):
        with mock.patch.object(inventory, 'get',
                               return_value={'count': 0, 'results': []}) as get:
            inventory.list_items({'item_type': 'service'}, a_context())
        self.assertEqual(get.call_args.args[2]['is_service'], 'true')

    def test_an_unknown_type_is_refused_rather_than_widened(self):
        with mock.patch.object(inventory, 'get') as get:
            result = inventory.list_items({'item_type': 'gadget'}, a_context())
        self.assertEqual(result.status, Status.INVALID)
        get.assert_not_called()

    def test_the_search_tool_no_longer_reads_as_a_total(self):
        rows = [{'name': f'Item {n}', 'sku': f'S{n}'} for n in range(40)]
        payload = {'count': 40, 'truncated': True, 'results': rows}
        with mock.patch.object(catalogue, 'get', return_value=payload):
            result = catalogue.search_catalogue_items({}, a_context())
        self.assertIn('a search shows at most 40', result.text)
        self.assertIn('NOT the number of items the company has', result.note)


class StockTransferCountTests(CompanyStub):
    """The third: the transfer list's own total, read from `pagination`."""

    def test_the_total_is_the_lists_not_the_page(self):
        transfers = [{'transfer_no': f'ST-{n}', 'status': 'APPROVED'} for n in range(57)]
        fetch = custom_page(transfers)
        with mock.patch.object(inventory, 'get', fetch):
            result = inventory.list_stock_transfers({}, a_context())
        self.assertEqual(result.status, Status.OK)
        self.assertEqual(fetch.calls[0], (inventory.TRANSFERS,
                         {'company_id': 'erp-uuid-1', 'page_size': inventory.SHOWN}))
        self.assertIn('57 stock transfers in total', result.text)
        self.assertEqual(result.data['total'], 57)

    def test_a_status_said_in_words_is_sent_as_erps(self):
        fetch = custom_page([])
        with mock.patch.object(inventory, 'get', fetch):
            result = inventory.list_stock_transfers({'status': 'pending'}, a_context())
        self.assertEqual(fetch.calls[0][1]['status'], 'PENDING_APPROVAL')
        self.assertEqual(result.status, Status.EMPTY)

    def test_an_unknown_status_is_refused_rather_than_widened(self):
        with mock.patch.object(inventory, 'get') as get:
            result = inventory.list_stock_transfers({'status': 'lost'}, a_context())
        self.assertEqual(result.status, Status.INVALID)
        self.assertIn('"lost" is not a document status', result.text)
        get.assert_not_called()

    def test_warehouses_go_by_the_names_erp_reads(self):
        fetch = custom_page([])
        with mock.patch.object(inventory, 'get', fetch):
            inventory.list_stock_transfers(
                {'from_warehouse': 'JS.R', 'to_warehouse': 'WH-001'}, a_context())
        params = fetch.calls[0][1]
        self.assertEqual(params['source_warehouse'], 'wh-jsr')
        self.assertEqual(params['destination_warehouse'], 'wh-ctg')

    def test_a_bad_date_is_refused(self):
        with mock.patch.object(inventory, 'get') as get:
            result = inventory.list_stock_transfers({'date_from': 'last spring'},
                                                    a_context())
        self.assertEqual(result.status, Status.INVALID)
        get.assert_not_called()


class MaterialIssueAndRequisitionCountTests(CompanyStub):

    def test_material_issues_by_warehouse_and_project(self):
        fetch = custom_page([{'issue_no': 'TCL-MI-1'}])
        with mock.patch.object(inventory, 'get', fetch), \
                mock.patch.object(_find, 'get', return_value={'count': 1, 'results': [
                    {'project_code': 'PB2', 'project_name': 'Purbachal Bridge'}]}):
            result = inventory.list_material_issues(
                {'warehouse': 'JS.R', 'project': 'Purbachal', 'status': 'draft'},
                a_context())
        params = fetch.calls[0][1]
        self.assertEqual((params['warehouse'], params['project'], params['status']),
                         ('wh-jsr', 'PB2', 'DRAFT'))
        self.assertIn('There is 1 material issue', result.text)

    def test_requisitions_send_no_company_and_report_erps_status_counts(self):
        stats = {'total_count': 12, 'total_amount': 5000.0, 'status_breakdown': {
            'DRAFT': {'label': 'Draft', 'count': 2},
            'SUBMITTED': {'label': 'Submitted', 'count': 10},
            'APPROVED': {'label': 'Approved', 'count': 0},
        }}
        fetch = custom_page([{'requisition_no': f'R-{n}'} for n in range(12)],
                            extra={'statistics': stats})
        with mock.patch.object(inventory, 'get', fetch):
            result = inventory.list_requisitions({'status': 'pending, draft'},
                                                 a_context())
        params = fetch.calls[0][1]
        self.assertNotIn('company_id', params)
        self.assertEqual(params['status'], 'SUBMITTED,DRAFT')
        self.assertIn('There are 12 requisitions', result.text)
        self.assertIn('By status: Draft 2, Submitted 10.', result.text)


class CreateMaterialIssueTests(CompanyStub):
    """The fourth: there is now a tool, and it asks before it writes."""

    UTILS = {
        'projects': [{'project_code': 'PB2', 'project_name': 'Purbachal Bridge'},
                     {'project_code': 'CE2', 'project_name': 'Cox Embankment'}],
        'warehouses': [{'id': 'wh-jsr', 'code': 'WH-695', 'name': 'JS.R'}],
        'cost_centers': [{'id': 31, 'cost_center_name': 'Bridge Deck'}],
    }

    def _get(self, path, context, params=None, **kwargs):
        if path == inventory.ISSUE_UTILS:
            return self.UTILS
        raise AssertionError(f'unexpected read {path}')

    def test_it_is_a_confirmed_write(self):
        spec = get_tool('create_material_issue')
        self.assertTrue(spec.mutating)
        self.assertEqual(spec.confirm, Confirm.ALWAYS)
        self.assertIsNotNone(spec.preview)
        self.assertEqual(spec.requires, (('material-issue', 'create'),))

    def test_no_project_asks_which_one_and_carries_what_was_said(self):
        with mock.patch.object(inventory, 'get', self._get):
            result = inventory.create_material_issue_preview(
                {'warehouse': 'JS.R', 'purpose': 'Deck pour'}, a_context())
        self.assertEqual(result.status, Status.PROPOSED)
        card = result.interaction
        self.assertEqual(card.kind, Kind.CHOICE)
        self.assertEqual(card.stage, Stage.PREVIEW)
        self.assertEqual(card.option_argument, 'project')
        self.assertEqual([o.id for o in card.options], ['PB2', 'CE2', 'decline'])
        self.assertEqual(card.arguments, {'warehouse': 'JS.R', 'purpose': 'Deck pour'})

    def test_the_form_is_built_from_the_projects_real_lists(self):
        search = {'count': 1, 'truncated': False, 'results': [
            {'id': 'i1', 'sku': 'CEM-1', 'name': 'Cement', 'base_uom': 'Bag',
             'is_service': False}]}
        with mock.patch.object(inventory, 'get', self._get), \
                mock.patch.object(catalogue, 'get', return_value=search), \
                mock.patch.object(_find, 'get', return_value={'count': 1, 'results': [
                    {'project_code': 'PB2', 'project_name': 'Purbachal Bridge'}]}), \
                mock.patch.object(inventory, 'post') as post:
            result = inventory.create_material_issue_preview(
                {'project': 'PB2', 'warehouse': 'jsr',
                 'lines': [{'item': 'cement', 'quantity': 10}]}, a_context())
        post.assert_not_called()
        self.assertEqual(result.status, Status.PROPOSED)
        card = result.interaction
        self.assertEqual(card.kind, Kind.FORM)
        fields = {f.name: f for f in card.fields}
        self.assertEqual(fields['warehouse_id'].value, 'wh-jsr')
        self.assertEqual(fields['cost_center_id'].value, '31')
        self.assertEqual(fields['issue_date'].value, date.today().isoformat())
        self.assertEqual(card.arguments, {
            'company_id': 'erp-uuid-1', 'project_code': 'PB2',
            'lines': [{'item_id': 'i1', 'quantity': '10'}],
        })
        self.assertIn('Nothing has been created', result.text)

    def test_an_ambiguous_item_is_asked_about(self):
        search = {'count': 2, 'truncated': False, 'results': [
            {'id': 'i1', 'sku': 'CEM-1', 'name': 'Cement OPC'},
            {'id': 'i2', 'sku': 'CEM-2', 'name': 'Cement PCC'}]}
        with mock.patch.object(inventory, 'get', self._get), \
                mock.patch.object(catalogue, 'get', return_value=search), \
                mock.patch.object(_find, 'get', return_value={'count': 1, 'results': [
                    {'project_code': 'PB2', 'project_name': 'Purbachal Bridge'}]}):
            result = inventory.create_material_issue_preview(
                {'project': 'PB2', 'lines': [{'item': 'cement', 'quantity': 1}]},
                a_context())
        self.assertEqual(result.status, Status.INVALID)
        self.assertIn('matches 2 catalogue items', result.text)

    def test_a_future_date_is_refused(self):
        tomorrow = (date.today() + timedelta(days=1)).isoformat()
        result = inventory.create_material_issue_preview(
            {'project': 'PB2', 'issue_date': tomorrow}, a_context())
        self.assertEqual(result.status, Status.INVALID)

    def test_the_click_posts_exactly_what_the_card_showed(self):
        answer = {'message': 'created', 'data': {
            'id': 'mi-1', 'issue_no': 'TCL-MI-261005-1', 'company': 'erp-uuid-1'}}
        with mock.patch.object(inventory, 'post', return_value=answer) as post:
            result = inventory.create_material_issue({
                'company_id': 'erp-uuid-1', 'project_code': 'PB2',
                'lines': [{'item_id': 'i1', 'quantity': '10'}],
                'warehouse_id': 'wh-jsr', 'cost_center_id': '31',
                'issue_date': '2026-10-05', 'purpose': 'Deck pour',
            }, a_context())
        post.assert_called_once()
        path, _context, payload = post.call_args.args
        self.assertEqual(path, inventory.CREATE_ISSUE)
        self.assertEqual(payload, {
            'warehouse_id': 'wh-jsr', 'project_code': 'PB2',
            'issue_date': '2026-10-05', 'cost_center_id': '31',
            'purpose': 'Deck pour',
            'lines': [{'item_id': 'i1', 'quantity': '10'}],
        })
        self.assertIn('TCL-MI-261005-1 created as a draft', result.text)
        self.assertEqual(result.references[0]['href'],
                         '/inventory-management/material-issue/mi-1?company=erp-uuid-1')

    def test_from_an_approved_requisition(self):
        listing = {'pagination': {'total_count': 1}, 'results': [
            {'id': 'req-1', 'requisition_no': 'REQ-0042',
             'requisition_status': 'APPROVED', 'project_name': 'Purbachal Bridge'}]}
        with mock.patch.object(inventory, 'get', return_value=listing):
            result = inventory.create_material_issue_preview(
                {'requisition': 'req-0042'}, a_context())
        self.assertEqual(result.status, Status.PROPOSED)
        self.assertEqual(result.interaction.arguments,
                         {'company_id': 'erp-uuid-1', 'requisition_id': 'req-1'})

        with mock.patch.object(inventory, 'post', return_value={'data': {}}) as post:
            inventory.create_material_issue(
                {**result.interaction.arguments, 'issue_date': '2026-10-05'},
                a_context())
        self.assertEqual(post.call_args.args[0], inventory.CREATE_ISSUE_FROM_REQUISITION)
        self.assertEqual(post.call_args.args[2],
                         {'requisition_id': 'req-1', 'issue_date': '2026-10-05'})

    def test_a_draft_requisition_cannot_be_issued_against(self):
        listing = {'results': [{'id': 'req-1', 'requisition_no': 'REQ-0042',
                                'requisition_status': 'DRAFT', 'status_display': 'Draft'}]}
        with mock.patch.object(inventory, 'get', return_value=listing):
            result = inventory.create_material_issue_preview(
                {'requisition': 'REQ-0042'}, a_context())
        self.assertEqual(result.status, Status.INVALID)
        self.assertIn('only be issued against an approved one', result.text)
