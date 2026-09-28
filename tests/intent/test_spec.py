"""``RequestSpec`` never trusts the model's JSON without checking it first."""
from django.test import SimpleTestCase

from agent.intent.spec import RequestSpec


class RequestSpecTests(SimpleTestCase):
    def test_a_well_formed_spec_round_trips(self):
        spec = RequestSpec.from_dict({
            'outcome': 'How many people were late yesterday',
            'mode': 'retrieve',
            'actions': ['query'],
            'subject': 'attendance',
            'entities': [{'kind': 'location', 'text': 'Gazipur'}],
            'period': {'kind': 'yesterday'},
            'group_by': ['department'],
            'filters': {'location': 'Gazipur'},
            'stated': ['period'],
            'inferred': ['group_by'],
            'unresolved': [],
            'continues_work': False,
            'capability_hints': ['attendance_today'],
        })
        self.assertEqual(spec.mode, 'retrieve')
        self.assertEqual(spec.actions, ('query',))
        self.assertEqual(spec.entities, ({'kind': 'location', 'text': 'Gazipur'},))
        self.assertEqual(spec.period, {'kind': 'yesterday'})
        self.assertEqual(spec.capability_hints, ('attendance_today',))
        self.assertEqual(spec.dropped, ())

    def test_a_non_dict_payload_yields_the_safe_default(self):
        spec = RequestSpec.from_dict('not json')
        self.assertEqual(spec.mode, 'converse')
        self.assertEqual(spec.actions, ())
        self.assertIn('<not a dict>', spec.dropped)

    def test_an_invented_mode_falls_back_to_converse_and_is_recorded(self):
        spec = RequestSpec.from_dict({'mode': 'do_anything'})
        self.assertEqual(spec.mode, 'converse')
        self.assertIn('mode', spec.dropped)

    def test_a_missing_mode_is_converse_without_being_flagged_dropped(self):
        spec = RequestSpec.from_dict({'outcome': 'hello'})
        self.assertEqual(spec.mode, 'converse')
        self.assertNotIn('mode', spec.dropped)

    def test_an_action_outside_the_enum_is_dropped_not_the_whole_list(self):
        spec = RequestSpec.from_dict({'actions': ['query', 'teleport']})
        self.assertEqual(spec.actions, ('query',))
        self.assertIn('actions', spec.dropped)

    def test_a_malformed_entity_is_skipped(self):
        spec = RequestSpec.from_dict({
            'entities': [{'kind': 'location', 'text': 'Gazipur'}, {'kind': 'x'}, 'oops'],
        })
        self.assertEqual(spec.entities, ({'kind': 'location', 'text': 'Gazipur'},))

    def test_unresolved_requires_a_known_consequence(self):
        spec = RequestSpec.from_dict({
            'unresolved': [
                {'field': 'period', 'consequence': 'ask'},
                {'field': 'location', 'consequence': 'guess'},
            ],
        })
        self.assertEqual(spec.unresolved, ({'field': 'period', 'consequence': 'ask'},))

    def test_period_drops_unknown_keys(self):
        spec = RequestSpec.from_dict({'period': {'kind': 'last_month', 'sneaky': 'x'}})
        self.assertEqual(spec.period, {'kind': 'last_month'})

    def test_filters_keep_only_string_and_scalar_values(self):
        spec = RequestSpec.from_dict({
            'filters': {'location': 'Gazipur', 'nested': {'a': 1}, 'count': 3},
        })
        self.assertEqual(spec.filters, {'location': 'Gazipur', 'count': '3'})

    def test_mutating_is_true_for_change_mode(self):
        self.assertTrue(RequestSpec.from_dict({'mode': 'change'}).mutating)

    def test_mutating_is_true_for_a_create_action(self):
        self.assertTrue(RequestSpec.from_dict({'actions': ['create']}).mutating)

    def test_a_read_is_not_mutating(self):
        self.assertFalse(RequestSpec.from_dict({
            'mode': 'retrieve', 'actions': ['query', 'compare'],
        }).mutating)

    def test_continues_work_is_coerced_to_bool(self):
        self.assertTrue(RequestSpec.from_dict({'continues_work': 'yes'}).continues_work)
        self.assertFalse(RequestSpec.from_dict({}).continues_work)
