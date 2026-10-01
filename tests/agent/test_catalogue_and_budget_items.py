"""The Item Catalogue tools, and adding one budget item directly.

Two replies users were given, and what they should have been:

* "I cannot add or update the catalogue because no Nexora tool is available
  for that action." -- there was no such tool. There are three now.
* "Nexora cannot build its budget from 'picket brick' alone. Please provide
  the item's dimensions and brick size, mortar details, foundation or footing,
  finishes..." -- to somebody who wanted to add one budget item. A budget item
  is an item, a quantity and a rate, and that is all `add_budget_item` asks.
"""
from unittest import mock

from django.test import SimpleTestCase

from agent.budgeting import decompose
from agent.interactions import Kind
from agent.tools.catalog.erp import (_scope, budget_build, budget_items, budgets,
                                     catalogue)
from agent.tools.registry import get_tool
from agent.tools.results import Status

from .test_create_tools import field
from .test_erp_tools import ONE_COMPANY, a_context

SUBS = {'count': 2, 'results': [
    {'id': 5, 'name': 'Bricks', 'category_name': 'Masonry'},
    {'id': 6, 'name': 'Cementitious', 'category_name': 'Binding'},
]}
UOM = {'uom': [{'id': 1, 'name': 'Number', 'symbol': 'Nos'},
               {'id': 2, 'name': 'Kilogram', 'symbol': 'KG'}]}

BRICK = {'id': 'item-uuid-1', 'sku': 'BRK-001', 'name': 'Picket brick',
         'base_uom': 'Nos', 'sub_category': 'Bricks', 'is_service': False}
LINE = {'id': 77, 'code': 'BOQI-PB2-0926-0009', 'item_name': 'Picket brick wall',
        'description': 'picket brick', 'quantity': '100', 'rate': '900',
        'estimated_cost': '90000.00', 'unit_symbol': 'Sqm',
        'boq_header_code': 'BOQH-2609-0001',
        'boq_budgeting_header_pk': 'hdr-1'}


def erp(search=(), subs=SUBS, uom=UOM):
    """A fake ERP for the catalogue's three reads."""
    def responder(path, context, params=None, **kwargs):
        if path == catalogue.SEARCH:
            return {'count': len(search), 'truncated': False, 'results': list(search)}
        if path == catalogue.SUB_CATEGORIES:
            return subs
        if path == catalogue.ITEM_UTILS:
            return uom
        raise AssertionError(f'unexpected ERP call: {path}')
    return responder


class SearchCatalogueTests(SimpleTestCase):

    def _run(self, arguments, search):
        with mock.patch.object(_scope, 'companies_for', return_value=ONE_COMPANY), \
                mock.patch.object(catalogue, 'get', side_effect=erp(search)) as get:
            return catalogue.search_catalogue_items(arguments, a_context()), get

    def test_matches_are_listed_with_sku_and_unit(self):
        result, get = self._run({'query': 'brick'}, [BRICK])
        self.assertEqual(result.status, Status.OK)
        self.assertIn('Picket brick [BRK-001] · Nos · Bricks', result.text)
        self.assertEqual(get.call_args.args[2]['q'], 'brick')
        self.assertEqual(get.call_args.args[2]['company_id'], 'erp-uuid-1')

    def test_nothing_found_offers_to_add_it(self):
        result, _get = self._run({'query': 'unobtainium'}, [])
        self.assertEqual(result.status, Status.EMPTY)
        self.assertIn('create_catalogue_item', result.note)

    def test_a_failed_search_is_unavailable_not_empty(self):
        with mock.patch.object(_scope, 'companies_for', return_value=ONE_COMPANY), \
                mock.patch.object(catalogue, 'get', side_effect=RuntimeError):
            result = catalogue.search_catalogue_items({'query': 'x'}, a_context())
        self.assertEqual(result.status, Status.UNAVAILABLE)


class CreateCatalogueItemTests(SimpleTestCase):

    def _preview(self, arguments, search=()):
        with mock.patch.object(_scope, 'companies_for', return_value=ONE_COMPANY), \
                mock.patch.object(catalogue, 'get', side_effect=erp(search)):
            return catalogue.create_catalogue_item_preview(arguments, a_context())

    def test_the_card_offers_erps_own_sub_categories_and_units(self):
        result = self._preview({'name': 'Picket brick'})
        self.assertEqual(result.status, Status.PROPOSED)
        card = result.interaction
        self.assertEqual(card.kind, Kind.FORM)
        self.assertEqual([o.label for o in field(card, 'sub_category').options],
                         ['Masonry › Bricks', 'Binding › Cementitious'])
        self.assertEqual([o.label for o in field(card, 'unit').options],
                         ['Nos — Number', 'KG — Kilogram'])
        for name in ('name', 'sub_category', 'unit', 'item_type'):
            self.assertTrue(field(card, name).required, name)

    def test_what_the_user_said_is_prefilled(self):
        card = self._preview({'name': 'Picket brick', 'sub_category': 'bricks',
                              'unit': 'nos', 'item_type': 'material'}).interaction
        self.assertEqual(field(card, 'sub_category').value, '5')
        self.assertEqual(field(card, 'unit').value, '1')
        self.assertEqual(field(card, 'item_type').value, 'is_stock_item')

    def test_an_item_of_the_same_name_is_warned_about_before_the_click(self):
        """ERP does not refuse a duplicate name; only the SKU is unique."""
        card = self._preview({'name': 'picket  brick'}, search=[BRICK]).interaction
        self.assertTrue(any('already exists' in w and 'BRK-001' in w
                            for w in card.warnings))

    def test_no_sku_is_ever_proposed(self):
        card = self._preview({'name': 'Picket brick'}).interaction
        self.assertNotIn('sku', [f.name for f in card.fields])
        self.assertNotIn('sku', card.arguments)

    def test_a_company_with_no_sub_categories_says_what_is_needed(self):
        with mock.patch.object(_scope, 'companies_for', return_value=ONE_COMPANY), \
                mock.patch.object(catalogue, 'get', side_effect=erp(
                    subs={'count': 0, 'results': []})):
            result = catalogue.create_catalogue_item_preview(
                {'name': 'Picket brick'}, a_context())
        self.assertEqual(result.status, Status.INVALID)
        self.assertIn('sub-categor', result.text)

    def test_the_handler_sends_what_erps_serializer_takes(self):
        with mock.patch.object(catalogue, 'post', return_value={
                'name': 'Picket brick', 'sku': 'BRK-002'}) as post:
            result = catalogue.create_catalogue_item({
                'company_id': 'erp-uuid-1', 'name': 'Picket brick',
                'sub_category': '5', 'unit': '1', 'item_type': 'is_stock_item',
            }, a_context())
        payload = post.call_args.args[2]
        self.assertEqual(payload['company'], 'erp-uuid-1')
        self.assertEqual(payload['sub_category'], '5')
        self.assertEqual({payload['base_uom'], payload['purchase_uom'],
                          payload['sale_uom']}, {'1'})
        self.assertTrue(payload['is_stock_item'])
        self.assertFalse(payload['is_service'])
        self.assertNotIn('sku', payload)
        self.assertIn('BRK-002', result.text)

    def test_a_service_is_never_also_a_stock_item(self):
        with mock.patch.object(catalogue, 'post', return_value={}) as post:
            catalogue.create_catalogue_item({
                'company_id': 'c', 'name': 'Mason', 'sub_category': '5',
                'unit': '1', 'item_type': 'is_service'}, a_context())
        payload = post.call_args.args[2]
        self.assertTrue(payload['is_service'])
        self.assertFalse(payload['is_stock_item'])

    def test_it_needs_erps_own_create_permission(self):
        spec = get_tool('create_catalogue_item')
        self.assertEqual(spec.requires, (('item', 'create'),))
        self.assertTrue(spec.mutating)


class UpdateCatalogueItemTests(SimpleTestCase):

    def _preview(self, arguments, search):
        with mock.patch.object(_scope, 'companies_for', return_value=ONE_COMPANY), \
                mock.patch.object(catalogue, 'get', side_effect=erp(search)):
            return catalogue.update_catalogue_item_preview(arguments, a_context())

    def test_one_match_gives_a_form_with_the_new_name(self):
        result = self._preview({'item': 'BRK-001', 'new_name': 'Picket brick 1st class'},
                               [BRICK])
        card = result.interaction
        self.assertEqual(card.kind, Kind.FORM)
        self.assertEqual(field(card, 'name').value, 'Picket brick 1st class')
        self.assertEqual(card.arguments['item_id'], 'item-uuid-1')

    def test_several_matches_ask_which(self):
        other = {**BRICK, 'id': 'item-uuid-2', 'sku': 'BRK-002',
                 'name': 'Picket brick 2nd class'}
        result = self._preview({'item': 'brick'}, [BRICK, other])
        self.assertEqual(result.interaction.kind, Kind.CHOICE)
        self.assertEqual(result.interaction.option_argument, 'item')

    def test_only_changed_safe_fields_are_sent(self):
        with mock.patch.object(catalogue, 'patch', return_value={
                'data': {'name': 'New', 'sku': 'BRK-001'}}) as patch:
            catalogue.update_catalogue_item({
                'item_id': 'item-uuid-1', 'name': 'New', 'is_active': 'false',
            }, a_context())
        self.assertIn('item-uuid-1', patch.call_args.args[0])
        self.assertEqual(patch.call_args.args[2], {'name': 'New', 'is_active': False})


class AddBudgetItemTests(SimpleTestCase):

    def _preview(self, arguments, search=(BRICK,), line=LINE, candidates=(),
                 already=()):
        with mock.patch.object(_scope, 'companies_for', return_value=ONE_COMPANY), \
                mock.patch.object(budget_build, '_find_line',
                                  return_value=(line, None, candidates)), \
                mock.patch.object(budgets, '_read_lines',
                                  return_value=(list(already), len(already), False)), \
                mock.patch.object(catalogue, 'get', side_effect=erp(search)):
            return budget_items.add_budget_item_preview(arguments, a_context())

    def _args(self, **extra):
        base = {'item_reference': 'BOQI-PB2-0926-0009', 'item': 'picket brick',
                'quantity': '5000', 'rate': '12'}
        base.update(extra)
        return base

    def test_item_quantity_and_rate_are_all_it_asks_for(self):
        result = self._preview(self._args())
        self.assertEqual(result.status, Status.PROPOSED)
        card = result.interaction
        self.assertEqual([f.name for f in card.fields],
                         ['quantity', 'rate', 'item_type'])
        self.assertEqual(field(card, 'quantity').value, '5000')
        self.assertEqual(field(card, 'rate').value, '12')
        self.assertEqual(card.arguments['sku'], 'BRK-001')
        self.assertEqual(card.arguments['budget_header_id'], 'hdr-1')
        self.assertTrue(any(f.label == 'Planned cost' and f.value == '60,000.00'
                            for f in card.facts))

    def test_no_model_is_asked_to_break_the_work_down(self):
        """The whole point: this path never reaches decomposition."""
        with mock.patch.object(decompose, 'decompose') as broken_down:
            self._preview(self._args())
        broken_down.assert_not_called()

    def test_missing_quantity_and_rate_are_asked_on_the_card(self):
        card = self._preview(self._args(quantity='', rate='')).interaction
        self.assertTrue(field(card, 'quantity').required)
        self.assertIsNone(field(card, 'quantity').value)
        self.assertTrue(field(card, 'rate').required)

    def test_an_item_not_in_the_catalogue_leads_to_adding_it(self):
        result = self._preview(self._args(), search=())
        self.assertEqual(result.status, Status.INVALID)
        self.assertIn('not in the Item Catalogue', result.text)
        self.assertIn('create_catalogue_item', result.note)
        self.assertIn('Do NOT ask the user for dimensions', result.note)

    def test_two_matching_items_is_a_choice(self):
        other = {**BRICK, 'sku': 'BRK-002', 'name': 'Picket brick 2nd class'}
        result = self._preview(self._args(item='brick'), search=(BRICK, other))
        self.assertEqual(result.interaction.kind, Kind.CHOICE)
        self.assertEqual(result.interaction.option_argument, 'item')
        self.assertEqual(result.interaction.arguments['quantity'], '5000')

    def test_two_matching_boq_lines_is_a_choice(self):
        result = self._preview(self._args(), line=None,
                               candidates=(LINE, {**LINE, 'code': 'BOQI-X-2'}))
        self.assertEqual(result.interaction.kind, Kind.CHOICE)
        self.assertEqual(result.interaction.option_argument, 'item_reference')
        self.assertEqual(result.interaction.arguments['item'], 'picket brick')

    def test_a_line_with_no_budget_says_one_will_be_started(self):
        card = self._preview(
            self._args(), line={**LINE, 'boq_budgeting_header_pk': None}).interaction
        self.assertEqual(card.arguments['budget_header_id'], '')
        self.assertTrue(any('no budget yet' in w for w in card.warnings))

    # -- over the BOQ line ---------------------------------------------------

    def test_an_item_costing_more_than_the_boq_line_is_warned_about(self):
        line = {**LINE, 'estimated_cost': '50000'}
        card = self._preview(self._args(), line=line).interaction      # 60,000
        warning = next(w for w in card.warnings if 'more than the BOQ line value' in w)
        self.assertIn('60,000.00', warning)
        self.assertIn('10,000.00 more', warning)
        self.assertIn('50,000.00', warning)

    def test_what_is_already_planned_counts_towards_it(self):
        line = {**LINE, 'estimated_cost': '100000'}
        card = self._preview(self._args(), line=line,
                             already=[{'planned_cost': '45000'}]).interaction
        self.assertTrue(any(f.label == 'Already planned on this line'
                            and f.value == '45,000.00' for f in card.facts))
        warning = next(w for w in card.warnings if 'more than the BOQ line value' in w)
        self.assertIn('105,000.00', warning)
        self.assertIn('5,000.00 more', warning)

    def test_an_item_within_the_line_is_not_warned_about(self):
        line = {**LINE, 'estimated_cost': '60000'}
        card = self._preview(self._args(), line=line).interaction
        self.assertFalse(any('more than' in w for w in card.warnings))

    def test_a_budget_that_cannot_be_read_does_not_stop_the_card(self):
        with mock.patch.object(_scope, 'companies_for', return_value=ONE_COMPANY), \
                mock.patch.object(budget_build, '_find_line', return_value=(LINE, None, ())), \
                mock.patch.object(budgets, '_read_lines', side_effect=RuntimeError('down')), \
                mock.patch.object(catalogue, 'get', side_effect=erp((BRICK,))):
            result = budget_items.add_budget_item_preview(self._args(), a_context())
        self.assertEqual(result.status, Status.PROPOSED)

    # -- the click -----------------------------------------------------------

    def _commit(self, saving=('pending', ''), **changed):
        arguments = {'company_id': 'erp-uuid-1', 'boq_line_id': '77',
                     'budget_header_id': 'hdr-1', 'sku': 'BRK-001',
                     'unit_code': 'Nos', 'quantity': '5,000', 'rate': '12.5',
                     'item_type': 'raw_material', 'item_name': 'Picket brick',
                     'line_code': 'BOQI-PB2-0926-0009', 'line_value': '60000',
                     'already_planned': '0'}
        arguments.update(changed)
        with mock.patch('agent.tools.catalog._erp_http.post',
                        return_value={'id': 'job-1'}) as post, \
                mock.patch.object(budget_items, '_save_now', return_value=saving):
            result = budget_items.add_budget_item(arguments, a_context())
        return result, post

    def test_a_confirmed_item_is_saved_and_said_to_be(self):
        result, _ = self._commit(saving=('saved', ''))
        self.assertEqual(result.status, Status.OK)
        self.assertIn('It is saved', result.text)
        self.assertIn('Picket brick was added to the budget of BOQI-PB2-0926-0009', result.text)
        self.assertIn('62,500.00', result.text)
        # ...and over the line, which the card warned about, is said again.
        self.assertIn('2,500.00 more than the BOQ line value', result.text)

    def test_a_row_erp_refuses_is_reported_with_its_reason(self):
        result, _ = self._commit(saving=('refused', 'Duplicate item on this budget'))
        self.assertEqual(result.status, Status.INVALID)
        self.assertIn('Duplicate item on this budget', result.text)
        self.assertIn('Nothing was saved', result.text)

    def test_a_slow_erp_ends_the_way_it_always_did(self):
        """Checked but not saved in time: the user is taken to the job."""
        result, _ = self._commit(saving=('pending', ''))
        self.assertEqual(result.status, Status.OK)
        self.assertIn('being checked', result.text)
        self.assertNotIn('saved.', result.text.replace('before anything is saved.', ''))

    def test_the_click_sends_one_row_to_the_budget_job(self):
        result, post = self._commit()
        self.assertEqual(result.status, Status.OK)
        payload = post.call_args.args[2]
        self.assertEqual(payload['spec'], 'budget-item')
        self.assertEqual(payload['params'], {'budget_header_id': 'hdr-1',
                                             'mode': 'update'})
        self.assertEqual(payload['rows'], [{
            'boq_item_sku': 'BRK-001', 'boq_item_type': 'raw_material',
            'planned_quantity': '5000.000', 'unit_code': 'Nos',
            'planned_rate': '12.500', 'consumption': '0',
        }])

    def test_a_rate_with_too_many_decimals_is_rounded_where_it_is_made(self):
        _result, post = self._commit(rate='12.34567')
        self.assertEqual(post.call_args.args[2]['rows'][0]['planned_rate'], '12.346')

    def test_a_zero_or_unreadable_figure_is_refused_before_erp(self):
        for changed in ({'quantity': '0'}, {'rate': 'twelve'}, {'quantity': ''}):
            with self.subTest(changed=changed):
                result, post = self._commit(**changed)
                self.assertEqual(result.status, Status.INVALID)
                post.assert_not_called()


class SaveNowTests(SimpleTestCase):
    """One confirmed row: checked, then imported, without a second click."""

    def _run(self, states, commit=None):
        states = list(states)
        posted = []

        def fake_get(path, context, params=None, **_):
            if path.endswith('/rows/'):
                return {'data': {'rows': [
                    {'errors_list': ['Item is not active'], 'commit_error': ''}]}}
            return {'data': states.pop(0) if len(states) > 1 else states[0]}

        def fake_post(path, context, data=None, **_):
            posted.append((path, data))
            if commit:
                raise commit
            return {}

        with mock.patch.object(budget_items, 'get', side_effect=fake_get), \
                mock.patch.object(budget_items, 'post', side_effect=fake_post), \
                mock.patch.object(budget_items, 'CHECK_WAIT', 0.05), \
                mock.patch.object(budget_items, 'SAVE_WAIT', 0.05):
            outcome = budget_items._save_now(a_context(), 'job-1', sleep=lambda _: None)
        return outcome, posted

    def test_a_row_that_passes_is_imported(self):
        outcome, posted = self._run([
            {'status': 'VALIDATING'},
            {'status': 'VALIDATED', 'valid_rows': 1, 'invalid_rows': 0},
            {'status': 'COMMITTING'},
            {'status': 'COMPLETED', 'committed_rows': 1},
        ])
        self.assertEqual(outcome, ('saved', ''))
        self.assertEqual(len(posted), 1)
        self.assertTrue(posted[0][0].endswith('/job-1/commit/'))
        # Strict: a job that completed by skipping the row is not "saved".
        self.assertEqual(posted[0][1], {'skip_invalid': False})

    def test_a_row_that_fails_the_check_is_never_imported(self):
        outcome, posted = self._run([
            {'status': 'VALIDATED', 'valid_rows': 0, 'invalid_rows': 1}])
        self.assertEqual(outcome, ('refused', 'Item is not active'))
        self.assertEqual(posted, [])

    def test_a_row_refused_on_import_is_refused_not_saved(self):
        outcome, _ = self._run([
            {'status': 'VALIDATED', 'valid_rows': 1},
            {'status': 'COMPLETED', 'committed_rows': 0, 'failed_rows': 1},
        ])
        self.assertEqual(outcome[0], 'refused')

    def test_a_check_that_does_not_finish_is_left_for_the_screen(self):
        outcome, posted = self._run([{'status': 'VALIDATING'}])
        self.assertEqual(outcome, ('pending', ''))
        self.assertEqual(posted, [])

    def test_an_import_that_cannot_be_started_is_left_for_the_screen(self):
        outcome, _ = self._run([{'status': 'VALIDATED', 'valid_rows': 1}],
                               commit=RuntimeError('refused'))
        self.assertEqual(outcome, ('pending', ''))

    def test_an_import_still_running_is_not_called_saved(self):
        outcome, _ = self._run([
            {'status': 'VALIDATED', 'valid_rows': 1}, {'status': 'COMMITTING'}])
        self.assertEqual(outcome, ('pending', ''))

    def test_the_full_budget_flow_is_untouched(self):
        """build_budget still stops at the check and sends the user to confirm."""
        with mock.patch('agent.tools.catalog._erp_http.post',
                        return_value={'id': 'job-9'}) as post, \
                mock.patch.object(budget_items, '_save_now') as save_now:
            result = budget_build.build_budget({
                'company_id': 'erp-uuid-1', 'budget_header_id': 'hdr-1',
                'rows': [{'boq_item_sku': 'BRK-001'}, {'boq_item_sku': 'CEM-001'}],
            }, a_context())
        save_now.assert_not_called()
        self.assertEqual(post.call_count, 1)
        self.assertIn('being checked', result.text)
        self.assertEqual(result.data['bulk_job_id'], 'job-9')


class BuildBudgetFallbackTests(SimpleTestCase):
    """When the breakdown cannot be worked out."""

    def _preview(self, arguments, side_effect):
        with mock.patch.object(_scope, 'companies_for', return_value=ONE_COMPANY), \
                mock.patch.object(budget_build, '_find_line',
                                  return_value=(LINE, None, ())), \
                mock.patch.object(decompose, 'decompose', side_effect=side_effect) as run:
            return budget_build.build_budget_preview(arguments, a_context()), run

    def test_it_does_not_ask_for_dimensions(self):
        failure = decompose.CannotDecompose(
            'This item could not be broken down from its description. '
            'dimensions and brick size mortar details foundation or footing')
        result, _run = self._preview({'item_reference': 'BOQI-PB2-0926-0009'}, failure)
        self.assertEqual(result.status, Status.INVALID)
        self.assertNotIn('mortar', result.text)
        self.assertNotIn('dimensions', result.text)
        self.assertIn('add_budget_item', result.note)
        self.assertIn('Do NOT ask for a list of dimensions', result.note)

    def test_what_the_user_said_reaches_the_breakdown(self):
        """It used to have no way in, so every retry failed identically."""
        failure = decompose.CannotDecompose('still no')
        _result, run = self._preview(
            {'item_reference': 'BOQI-PB2-0926-0009',
             'details': '10 inch wall, first class brick, 1:4 mortar'}, failure)
        description = run.call_args.args[0]
        self.assertIn('picket brick', description)
        self.assertIn('first class brick, 1:4 mortar', description)

    def test_build_budget_accepts_details(self):
        self.assertIn('details',
                      get_tool('build_budget').parameters['properties'])
