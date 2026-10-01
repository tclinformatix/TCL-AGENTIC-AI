"""Reading a whole ERP list, and answering only for what was asked.

Two wrong answers users were actually given, pinned:

* **"There are 895 budget items under this BOQ"** for a BOQ line with a
  handful. The tool sent a filter name ERP does not read; ERP ignores unknown
  filters and returned the company.
* **A BOQ with more than 100 lines reported as 100**, with a total to match.
  ERP clamps `page_size` to 100 and only the first page was read.
"""
from unittest import mock

from django.test import SimpleTestCase

from agent.tools.catalog import _erp_http as http
from agent.tools.catalog.erp import _scope, boq, budgets
from agent.tools.results import Status

from .test_erp_tools import ONE_COMPANY, a_context


def paged(all_rows, page_size=100):
    """A fake ERP list endpoint over ``all_rows``; records every call."""
    calls = []

    def fetch(path, context, params=None, **kwargs):
        params = dict(params or {})
        calls.append((path, params))
        size = min(int(params.get('page_size') or 20), page_size)
        page = int(params.get('page') or 1)
        start = (page - 1) * size
        return {'count': len(all_rows), 'results': all_rows[start:start + size]}

    fetch.calls = calls
    return fetch


class FetchAllTests(SimpleTestCase):

    def test_every_page_is_read(self):
        fetch = paged([{'n': n} for n in range(250)])
        found, total, truncated = http.fetch_all('/x/', None, {'a': 1}, fetch=fetch)
        self.assertEqual(len(found), 250)
        self.assertEqual(total, 250)
        self.assertFalse(truncated)
        self.assertEqual([c[1].get('page') for c in fetch.calls], [None, 2, 3])
        self.assertTrue(all(c[1]['page_size'] == 100 for c in fetch.calls))

    def test_one_page_is_one_call(self):
        fetch = paged([{'n': 1}])
        found, total, truncated = http.fetch_all('/x/', None, {}, fetch=fetch)
        self.assertEqual((len(found), total, truncated), (1, 1, False))
        self.assertEqual(len(fetch.calls), 1)

    def test_the_ceiling_is_reported_not_hidden(self):
        fetch = paged([{'n': n} for n in range(350)])
        found, total, truncated = http.fetch_all('/x/', None, {}, fetch=fetch,
                                                 max_pages=2)
        self.assertEqual(len(found), 200)
        self.assertEqual(total, 350)
        self.assertTrue(truncated)

    def test_an_unreadable_first_page_is_none(self):
        found, _total, _truncated = http.fetch_all(
            '/x/', None, {}, fetch=lambda *a, **k: 'nonsense')
        self.assertIsNone(found)

    def test_a_list_that_stops_answering_ends_the_read(self):
        def fetch(path, context, params=None, **kwargs):
            if (params or {}).get('page'):
                return {'count': 500, 'results': []}
            return {'count': 500, 'results': [{'n': 1}]}
        found, total, truncated = http.fetch_all('/x/', None, {}, fetch=fetch)
        self.assertEqual(len(found), 1)
        self.assertTrue(truncated)


class LongBoqTests(SimpleTestCase):

    def test_a_boq_past_one_page_is_totalled_whole(self):
        lines = [{'item_name': f'Item {n}', 'quantity': '1', 'rate': '10',
                  'estimated_cost': '10.00', 'unit_symbol': 'm',
                  'code': f'BOQI-X-{n:04d}'} for n in range(140)]
        with mock.patch.object(_scope, 'companies_for', return_value=ONE_COMPANY), \
                mock.patch.object(boq, 'get', side_effect=paged(lines)):
            result = boq.boq_summary({'boq_code': 'BOQH-2609-0001'}, a_context())
        self.assertEqual(result.status, Status.OK)
        self.assertIn('has 140 line item(s)', result.text)
        self.assertIn('1,400.00', result.text)
        self.assertEqual(len(result.data), 140)
        self.assertIn('showing 60 of 140', result.text)

    def test_line_codes_are_listed(self):
        lines = [{'item_name': 'Brick work', 'quantity': '2', 'rate': '5',
                  'estimated_cost': '10.00', 'unit_symbol': 'm',
                  'code': 'BOQI-X-0001'}]
        with mock.patch.object(_scope, 'companies_for', return_value=ONE_COMPANY), \
                mock.patch.object(boq, 'get', side_effect=paged(lines)):
            result = boq.boq_summary({'boq_code': 'BOQH-2609-0001'}, a_context())
        self.assertIn('BOQI-X-0001', result.text)
        self.assertIn('2 m @ 5.00 = 10.00', result.text)


def a_budget_line(name, cost, kind='raw_material', version='1'):
    return {
        'boq_item': {'name': name, 'sku': 'S-1'},
        'boq_item_type': kind,
        'planned_quantity': '1', 'planned_rate': cost, 'planned_cost': cost,
        'unit': {'name': 'Kilogram', 'symbol': 'KG'},
        'consumption': '0', 'committed_quantity': '0',
        'boq_budgeting_header_title': 'Brick work',
        'boq_budgeting_header_version': version,
    }


def grouped(lines):
    """Budget lines in the shape ERP's company list really returns."""
    by_type = {}
    for line in lines:
        by_type.setdefault(line['boq_item_type'], []).append(line)
    return {'count': len(lines), 'results': {
        'item_types': [
            {kind: [{'Category': {'data': rows, 'total_cost': 0,
                                  'total_quantity': 0}}],
             'total_cost': 0, 'total_quantity': 0}
            for kind, rows in by_type.items()
        ],
        'page_total': {}, 'grand_total': {},
    }}


class BudgetStatusFilterTests(SimpleTestCase):
    """The '895 budget items' answer."""

    def _run(self, arguments, responder):
        with mock.patch.object(_scope, 'companies_for', return_value=ONE_COMPANY), \
                mock.patch.object(budgets, 'get', side_effect=responder) as get:
            result = budgets.budget_status(arguments, a_context())
        return result, get

    def test_the_boq_filter_uses_the_name_erp_reads(self):
        result, get = self._run(
            {'boq_code': 'BOQH-2609-0001'},
            lambda *a, **k: {'count': 0, 'results': []},
        )
        params = get.call_args_list[0].args[2]
        self.assertEqual(params.get('boq_budgeting_header_code'), 'BOQH-2609-0001')
        self.assertNotIn('boq_header_code', params)
        self.assertEqual(result.status, Status.EMPTY)

    def test_rows_erp_did_not_filter_are_not_counted(self):
        """Even if ERP ignores the filter again, the company is not the answer."""
        everything = (
            [{'id': f'b{n}', 'title': 'Other', 'status_display': 'Draft',
              'boq_header_code': 'BOQH-OTHER'} for n in range(895)]
            + [{'id': 'mine', 'title': 'Brick work', 'status_display': 'Draft',
                'boq_header_code': 'BOQH-2609-0001'}]
        )
        result, _get = self._run({'boq_code': 'BOQH-2609-0001'}, paged(everything))
        self.assertEqual(result.status, Status.OK)
        self.assertTrue(result.text.startswith('1 budget(s) under BOQ BOQH-2609-0001'))
        self.assertNotIn('895', result.text)
        self.assertNotIn('896', result.text)

    def test_budgets_are_not_called_budget_items(self):
        result, _get = self._run(
            {'boq_code': 'BOQH-1'},
            paged([{'id': 'b1', 'title': 'T', 'status_display': 'Draft',
                    'boq_header_code': 'BOQH-1'}]),
        )
        self.assertIn('not one budget item', result.text)
        self.assertIn('budget_id b1', result.text)

    def test_a_boq_line_code_returns_that_lines_budget_items(self):
        line = {'id': 77, 'code': 'BOQI-SHANTO_SQA PROJECT-0926-0009',
                'item_name': 'Picket brick', 'estimated_cost': '1000.00',
                'boq_budgeting_header_pk': 'hdr-1'}
        seen = []

        def responder(path, context, params=None, **kwargs):
            seen.append((path, dict(params or {})))
            if path == budgets.BOQ_LINES:
                return {'count': 1, 'results': [line]}
            return grouped([a_budget_line('Brick', '300.00'),
                            a_budget_line('Mason', '200.00', kind='service')])

        result, _get = self._run(
            {'boq_item_code': 'BOQI-SHANTO_SQA PROJECT-0926-0009'}, responder)
        self.assertEqual(result.status, Status.OK)
        self.assertIn('has 2 budget item(s)', result.text)
        self.assertIn('500.00', result.text)
        self.assertIn('500.00 under it', result.text)
        line_call = [p for path, p in seen if path == budgets.LINES][0]
        self.assertEqual(line_call['boq_header_line_item_pk'], 77)
        self.assertEqual(line_call['boq_budgeting_header_id'], 'hdr-1')

    def test_a_line_code_in_the_boq_slot_is_still_a_line(self):
        line = {'id': 5, 'code': 'BOQI-X-0001', 'item_name': 'Wall',
                'boq_budgeting_header_pk': None}
        result, _get = self._run(
            {'boq_code': 'boqi-x-0001'},
            lambda *a, **k: {'count': 1, 'results': [line]},
        )
        self.assertEqual(result.status, Status.EMPTY)
        self.assertIn('0 budget items', result.text)

    def test_an_unknown_line_code_is_not_guessed(self):
        result, _get = self._run(
            {'boq_item_code': 'BOQI-NOPE'},
            lambda *a, **k: {'count': 0, 'results': []},
        )
        self.assertEqual(result.status, Status.INVALID)


class BudgetLineShapeTests(SimpleTestCase):
    """ERP groups budget lines by type and category; that must be readable."""

    def _run(self, payload):
        with mock.patch.object(_scope, 'companies_for', return_value=ONE_COMPANY), \
                mock.patch.object(budgets, 'get', return_value=payload):
            return budgets.budget_status({'budget_id': 'hdr-1'}, a_context())

    def test_the_grouped_shape_is_read(self):
        result = self._run(grouped([
            a_budget_line('Cement', '4600.00'),
            a_budget_line('Mason', '8000.00', kind='service'),
        ]))
        self.assertEqual(result.status, Status.OK)
        self.assertIn('12,600.00', result.text)
        self.assertIn('- Cement: 1 KG @ 4,600.00 = 4,600.00', result.text)

    def test_an_empty_grouped_answer_is_empty_not_unavailable(self):
        result = self._run({'count': 0, 'results': {
            'item_types': [], 'page_total': {}, 'grand_total': {}}})
        self.assertEqual(result.status, Status.EMPTY)

    def test_only_the_newest_version_is_counted(self):
        result = self._run(grouped([
            a_budget_line('Cement', '100.00', version='1'),
            a_budget_line('Cement', '150.00', version='2'),
        ]))
        self.assertIn('has 1 line(s)', result.text)
        self.assertIn('150.00', result.text)
        self.assertNotIn('250.00', result.text)
