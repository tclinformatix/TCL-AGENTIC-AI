"""Parsing the one thing the model is asked for, and dropping everything else.

The model is asked for quantities per unit of work and nothing more. The prompt
says so four different ways -- and a model asked to budget something will still
sometimes attach a rate, because attaching a rate is what budgeting looks like.

So the prohibition is enforced here rather than requested there. Stripping the
field is the difference between a rule and a request, and the failure it
prevents is the expensive kind: an invented rate looks exactly like one from a
purchase order, and somebody puts it in a tender.
"""
from django.test import SimpleTestCase

from agent.budgeting.decompose import CannotDecompose, normalise, _parse


class ParseTests(SimpleTestCase):

    def test_plain_json(self):
        parsed = _parse('{"components": []}')
        self.assertEqual(parsed, {'components': []})

    def test_a_fenced_block_is_unwrapped(self):
        """Told not to use markdown fences, models still sometimes do, and a
        breakdown that was correct is not worth discarding over backticks."""
        parsed = _parse('```json\n{"components": [], "needs": []}\n```')
        self.assertEqual(parsed['components'], [])

    def test_a_preamble_before_the_object_is_survived(self):
        parsed = _parse('Here is the breakdown:\n{"components": []}')
        self.assertEqual(parsed, {'components': []})

    def test_nothing_readable_raises(self):
        with self.assertRaises(CannotDecompose):
            _parse('I cannot do that.')


class NormaliseTests(SimpleTestCase):

    def _one(self, **overrides):
        component = {
            'name': 'Cement OPC 42.5N', 'kind': 'raw_material',
            'unit': 'kg', 'per_unit': 400, 'basis': 'standard 30 MPa mix',
        }
        component.update(overrides)
        return normalise({'components': [component]})

    def test_a_clean_component_survives(self):
        components, needs = self._one()
        self.assertEqual(components[0]['name'], 'Cement OPC 42.5N')
        self.assertEqual(components[0]['per_unit'], '400')
        self.assertEqual(needs, [])

    def test_every_invented_price_is_stripped(self):
        """The whole reason this function exists rather than trusting the
        prompt."""
        components, _needs = self._one(
            rate=11.5, price=11.5, cost=4600, unit_price=11.5,
            total=4600, estimated_cost=4600,
        )
        for key in ('rate', 'price', 'cost', 'unit_price', 'total',
                    'estimated_cost'):
            self.assertNotIn(key, components[0])

    def test_an_unknown_kind_becomes_raw_material(self):
        """ERP requires one of three, and most components are materials. Not
        guessed at cleverly -- a wrong kind is a mis-categorised line, while a
        dropped component is a budget that is quietly too cheap."""
        components, _needs = self._one(kind='consumable')
        self.assertEqual(components[0]['kind'], 'raw_material')

    def test_kind_spelling_is_tolerated(self):
        components, _needs = self._one(kind='Raw Material')
        self.assertEqual(components[0]['kind'], 'raw_material')

    def test_a_component_with_no_quantity_is_not_a_component(self):
        components, _needs = self._one(per_unit=None)
        self.assertEqual(components, [])

    def test_a_zero_or_negative_coefficient_is_dropped(self):
        for value in (0, '-5'):
            with self.subTest(value=value):
                components, _needs = self._one(per_unit=value)
                self.assertEqual(components, [])

    def test_needs_are_carried_through_as_a_list(self):
        _components, needs = normalise({'components': [], 'needs': 'a mix design'})
        self.assertEqual(needs, ['a mix design'])
