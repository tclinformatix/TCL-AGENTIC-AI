"""Matching a component to a real Item, and pricing it from real history.

Both are places where a guess would be invisible. An item matched to the wrong
cement produces a budget that is entirely plausible and about the wrong
material; a rate invented rather than looked up looks exactly like one from a
purchase order. So both refuse to guess, and these tests pin the refusals.
"""
from unittest import mock

from django.test import SimpleTestCase

from agent.budgeting import rates, resolve

CEMENTS = [
    {'sku': 'CEM-OPC-425', 'name': 'Cement OPC 42.5N', 'base_uom': 'kg'},
    {'sku': 'CEM-PCC-325', 'name': 'Cement PCC 32.5N', 'base_uom': 'kg'},
]


def a_context():
    return mock.Mock(user_token='token')


class ResolveTests(SimpleTestCase):

    def _resolve(self, names, results):
        with mock.patch.object(resolve, 'get', return_value={'results': results}):
            return resolve.resolve_all(
                [{'name': name, 'kind': 'raw_material', 'unit': 'kg',
                  'per_unit': '400'} for name in names],
                a_context(), 'erp-uuid-1',
            )

    def test_an_exact_name_match_wins(self):
        components, unresolved = self._resolve(['Cement OPC 42.5N'], CEMENTS)
        self.assertEqual(components[0]['item']['sku'], 'CEM-OPC-425')
        self.assertEqual(unresolved, [])

    def test_word_order_does_not_matter(self):
        """An estimator writes '20mm stone chips'; a store catalogues 'Stone
        chips 20mm downgraded'. They are the same thing."""
        components, _unresolved = self._resolve(['20mm stone chips'], [
            {'sku': 'AGG-CH-20', 'name': 'Stone chips 20mm downgraded'},
            {'sku': 'AGG-CH-12', 'name': 'Stone chips 12mm downgraded'},
        ])
        self.assertEqual(components[0]['item']['sku'], 'AGG-CH-20')

    def test_two_equally_good_matches_is_a_question_not_a_coin_flip(self):
        """Picking the first of two plausible cements is how a budget quietly
        prices the wrong material."""
        components, unresolved = self._resolve(['Cement'], CEMENTS)
        self.assertIsNone(components[0]['item'])
        self.assertEqual(unresolved[0]['reason'], 'ambiguous')
        self.assertEqual(len(unresolved[0]['alternatives']), 2)

    def test_an_unmatched_component_is_kept_not_dropped(self):
        """Dropping it would make the budget look complete and cheap at once,
        which is the worst pair of errors available here."""
        components, unresolved = self._resolve(['Unobtainium'], [])
        self.assertEqual(len(components), 1)
        self.assertIsNone(components[0]['item'])
        self.assertEqual(unresolved[0]['reason'], 'missing')

    def test_a_failed_search_is_reported_not_treated_as_no_match(self):
        with mock.patch.object(resolve, 'get', side_effect=RuntimeError('down')):
            components, unresolved = resolve.resolve_all(
                [{'name': 'Cement', 'per_unit': '1'}], a_context(), 'c',
            )
        self.assertIsNone(components[0]['item'])
        self.assertEqual(unresolved[0]['reason'], 'unavailable')


class RateTests(SimpleTestCase):

    def _price(self, entries):
        with mock.patch.object(rates, 'get', return_value={'entries': entries}):
            return rates.price({'sku': 'CEM-OPC-425'}, a_context(), 'erp-uuid-1')

    def test_a_preferred_suppliers_price_wins(self):
        """It is the price this company would actually pay."""
        rate, source, label = self._price([
            {'source': 'last_purchase_price', 'rate': '12.00',
             'label': 'Last purchase from Seven Rings', 'preferred_supplier': False},
            {'source': 'last_purchase_price', 'rate': '11.50',
             'label': 'Last purchase from Shah Cement', 'preferred_supplier': True},
        ])
        self.assertEqual(rate, '11.50')
        self.assertIn('Shah Cement', label)

    def test_a_purchase_outranks_an_approved_budget(self):
        """What was paid beats what was planned."""
        rate, source, _label = self._price([
            {'source': 'approved_budget', 'rate': '13.25'},
            {'source': 'last_purchase_price', 'rate': '11.50'},
        ])
        self.assertEqual(rate, '11.50')
        self.assertEqual(source, 'last_purchase_price')

    def test_the_date_is_carried_into_the_label(self):
        """So the card can say when, and a stale rate is visibly stale."""
        _rate, _source, label = self._price([
            {'source': 'last_purchase_price', 'rate': '11.50',
             'label': 'Last purchase', 'as_of': '2025-02-11'},
        ])
        self.assertIn('2025-02-11', label)

    def test_no_history_is_no_rate_rather_than_a_guess(self):
        """'We have never bought this' leads to asking the person, which is a
        good outcome. Substituting anything would invent the number this whole
        module exists to avoid inventing."""
        self.assertEqual(self._price([]), (None, None, None))

    def test_an_erp_failure_is_no_rate_not_an_error(self):
        with mock.patch.object(rates, 'get', side_effect=RuntimeError('down')):
            self.assertEqual(
                rates.price({'sku': 'X'}, a_context(), 'c'), (None, None, None),
            )

    def test_components_without_an_item_get_no_rate(self):
        priced = rates.price_all(
            [{'name': 'Unmatched', 'item': None}], a_context(), 'c',
        )
        self.assertIsNone(priced[0]['rate'])
        self.assertIsNone(priced[0]['rate_source_label'])


class WebFallbackTests(SimpleTestCase):
    """Position four in the ordering, and the boundary around it.

    The point of the ladder is that a figure's defensibility is visible on the
    line it is written on. So the tests that matter are not "does the web
    lookup work" -- that is `test_web_rates.py` -- but "does it stay in its
    place": never before the company's own data, never when it is switched
    off, and never unlabelled.
    """

    def _price(self, erp_answer, web_answer, enabled=True):
        from agent.rates import web as web_module

        with mock.patch.object(rates, 'get', return_value=erp_answer):
            with mock.patch.object(web_module, 'enabled', return_value=enabled):
                with mock.patch.object(web_module, 'lookup',
                                       return_value=web_answer) as looked_up:
                    result = rates.price(
                        {'sku': 'CEM-001', 'name': 'Cement OPC 53'},
                        a_context(), 'erp-uuid-1', unit='bag',
                    )
        return result, looked_up

    def test_the_companys_own_price_is_never_overtaken_by_the_web(self):
        (rate, source, _label), looked_up = self._price(
            {'entries': [{'source': 'last_purchase_price', 'rate': '540',
                          'preferred_supplier': True, 'as_of': '2026-08-01'}]},
            {'rate': '610', 'source_label': 'Cement Index',
             'fetched_on': '2026-09-24', 'unit': 'bag'},
        )
        self.assertEqual(rate, '540')
        self.assertEqual(source, 'last_purchase_price')
        # And it did not even look. A fetch on the path of a reply that was
        # never going to use the answer is a slower reply for nothing.
        looked_up.assert_not_called()

    def test_the_web_fills_in_only_where_the_company_has_no_history(self):
        (rate, source, label), _ = self._price(
            {'entries': []},
            {'rate': '610', 'source_label': 'Cement Index',
             'fetched_on': '2026-09-24', 'unit': 'bag'},
        )
        self.assertEqual(rate, '610')
        self.assertEqual(source, 'web')
        # The label is what reaches the card, so it has to carry both where it
        # came from and when.
        self.assertIn('Cement Index', label)
        self.assertIn('2026-09-24', label)
        self.assertIn('per bag', label)

    def test_switched_off_it_is_as_if_it_were_not_there(self):
        (rate, source, _label), looked_up = self._price(
            {'entries': []},
            {'rate': '610', 'source_label': 'Cement Index',
             'fetched_on': '2026-09-24'},
            enabled=False,
        )
        self.assertIsNone(rate)
        self.assertIsNone(source)
        looked_up.assert_not_called()

    def test_nothing_anywhere_stays_none_rather_than_becoming_a_number(self):
        (rate, source, label), _ = self._price({'entries': []}, None)
        self.assertEqual((rate, source, label), (None, None, None))


class NarrowingTheSearchTests(SimpleTestCase):
    """An estimator's words are not a store's words.

    The model names materials the way a BOQ does — "Cement OPC 42.5N",
    "Coarse sand FM 2.5", "20mm stone chips" — and the catalogue holds
    "Cement", "Sand", "Stone". A substring search for the full phrase matches
    nothing, so every component came back unresolved and a budget for
    perfectly ordinary concrete priced not one of its materials.

    Found live: eleven components, zero matches, and a card that could only
    say there was nothing to budget.
    """

    def test_the_full_phrase_is_tried_first(self):
        """If the catalogue really does hold the specific grade, that wins.
        The fallback must not cost precision where precision exists."""
        self.assertEqual(resolve._narrowings('Cement OPC 42.5N')[0],
                         'Cement OPC 42.5N')

    def test_it_falls_back_to_the_material_itself(self):
        tries = resolve._narrowings('Cement OPC 42.5N')
        self.assertIn('Cement', tries)

    def test_measurements_and_qualifiers_are_dropped(self):
        self.assertIn('stone chips', resolve._narrowings('20mm stone chips'))
        self.assertIn('sand', [t.lower() for t in
                               resolve._narrowings('Coarse sand FM 2.5')])

    def test_the_first_hit_wins_and_later_narrowings_are_not_run(self):
        calls = []

        def fake_search(term, context, company_id):
            calls.append(term)
            return [{'sku': 'IS-1', 'name': 'Cement OPC 42.5N'}] if len(calls) == 1 else []

        with mock.patch.object(resolve, '_one_search', fake_search):
            found = resolve._candidates('Cement OPC 42.5N', a_context(), 'c1')
        self.assertEqual(len(calls), 1)
        self.assertEqual(found[0]['sku'], 'IS-1')

    def test_a_generic_catalogue_is_reached_by_narrowing(self):
        def fake_search(term, context, company_id):
            return [{'sku': 'IS-00125-007', 'name': 'Cement'}] if term == 'Cement' else []

        with mock.patch.object(resolve, '_one_search', fake_search):
            found = resolve._candidates('Cement OPC 42.5N', a_context(), 'c1')
        self.assertEqual(found[0]['name'], 'Cement')

    def test_a_search_that_never_answers_stays_unavailable_not_empty(self):
        """"The catalogue could not be searched" and "you do not stock this"
        need two different sentences."""
        with mock.patch.object(resolve, '_one_search', lambda *a: None):
            self.assertIsNone(
                resolve._candidates('Cement OPC 42.5N', a_context(), 'c1'))

    def test_finding_nothing_anywhere_is_empty_not_unavailable(self):
        with mock.patch.object(resolve, '_one_search', lambda *a: []):
            self.assertEqual(
                resolve._candidates('Unobtainium', a_context(), 'c1'), [])


class MergingComponentsOntoOneItemTests(SimpleTestCase):
    """Two components, one catalogue item, one budget line.

    "Mixing water" and "curing water" both resolve to Water; "needle vibrator"
    and "vibrator hire" to the same plant line. ERP's budget spec calls that a
    duplicate and refuses the **whole document** — five good budget lines were
    rejected live because two of them named one item twice.

    Adding the coefficients is the right answer rather than a workaround: the
    same material at the same rate, wanted in two places, is one quantity to
    buy.
    """

    def _components(self, *entries):
        return [
            {'name': name, 'per_unit': per_unit,
             'item': {'sku': sku, 'name': sku} if sku else None,
             'kind': 'raw_material', 'unit': 'L'}
            for name, per_unit, sku in entries
        ]

    def test_two_components_on_one_sku_become_one_line(self):
        merged = resolve.merge_by_item(self._components(
            ('Mixing water', '180', 'IS-W-1'),
            ('Curing water', '50', 'IS-W-1'),
        ))
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]['per_unit'], '230')

    def test_the_line_still_says_what_it_covers(self):
        merged = resolve.merge_by_item(self._components(
            ('Mixing water', '180', 'IS-W-1'),
            ('Curing water', '50', 'IS-W-1'),
        ))
        self.assertEqual(merged[0]['name'], 'Mixing water + Curing water')
        self.assertEqual(merged[0]['covers'], ['Mixing water', 'Curing water'])

    def test_three_or_more_are_counted_rather_than_listed(self):
        merged = resolve.merge_by_item(self._components(
            ('Mixing water', '180', 'IS-W-1'),
            ('Curing water', '50', 'IS-W-1'),
            ('Washing water', '20', 'IS-W-1'),
        ))
        self.assertEqual(merged[0]['per_unit'], '250')
        self.assertIn('2 more', merged[0]['name'])

    def test_different_items_are_left_alone(self):
        merged = resolve.merge_by_item(self._components(
            ('Cement', '400', 'IS-C-1'),
            ('Sand', '0.45', 'IS-S-1'),
        ))
        self.assertEqual(len(merged), 2)

    def test_unmatched_components_are_never_merged(self):
        """Two unmatched names are two different unknowns. Collapsing them
        would hide one of the gaps the card exists to show."""
        merged = resolve.merge_by_item(self._components(
            ('Something odd', '1', None),
            ('Something else odd', '2', None),
        ))
        self.assertEqual(len(merged), 2)
