"""``decide()`` turns unresolved fields into one action for the turn."""
from django.test import SimpleTestCase

from agent.intent.policy import decide
from agent.intent.spec import RequestSpec


def spec_with(unresolved, mutating_action=None):
    data = {'unresolved': unresolved}
    if mutating_action:
        data['actions'] = [mutating_action]
    return RequestSpec.from_dict(data)


class DecideTests(SimpleTestCase):
    def test_no_unresolved_fields_proceeds(self):
        decision = decide(spec_with([]))
        self.assertTrue(decision.can_proceed)
        self.assertIsNone(decision.ask_field)
        self.assertEqual(decision.assumed, ())
        self.assertFalse(decision.blocked_write)

    def test_context_is_a_no_op(self):
        decision = decide(spec_with([{'field': 'period', 'consequence': 'context'}]))
        self.assertTrue(decision.can_proceed)
        self.assertEqual(decision.assumed, ())

    def test_assume_on_a_read_proceeds_and_is_disclosed(self):
        decision = decide(spec_with([{'field': 'period', 'consequence': 'assume'}]))
        self.assertTrue(decision.can_proceed)
        self.assertEqual(decision.assumed, ('period',))

    def test_assume_on_a_write_is_upgraded_to_a_question(self):
        decision = decide(spec_with(
            [{'field': 'employee', 'consequence': 'assume'}], mutating_action='create',
        ))
        self.assertFalse(decision.can_proceed)
        self.assertEqual(decision.ask_field, 'employee')
        self.assertEqual(decision.assumed, ())

    def test_ask_stops_the_turn(self):
        decision = decide(spec_with([{'field': 'location', 'consequence': 'ask'}]))
        self.assertFalse(decision.can_proceed)
        self.assertEqual(decision.ask_field, 'location')

    def test_must_resolve_before_write_blocks_only_when_mutating(self):
        read_decision = decide(spec_with(
            [{'field': 'employee', 'consequence': 'must_resolve_before_write'}],
        ))
        self.assertFalse(read_decision.blocked_write)

        write_decision = decide(spec_with(
            [{'field': 'employee', 'consequence': 'must_resolve_before_write'}],
            mutating_action='create',
        ))
        self.assertTrue(write_decision.blocked_write)
        self.assertEqual(write_decision.ask_field, 'employee')

    def test_only_the_first_field_needing_a_question_is_surfaced(self):
        decision = decide(spec_with([
            {'field': 'period', 'consequence': 'ask'},
            {'field': 'location', 'consequence': 'ask'},
        ]))
        self.assertEqual(decision.ask_field, 'period')

    def test_an_ask_before_it_wins_over_a_later_assume_upgrade(self):
        # 'ask' already claimed the turn's one question; the later mutating
        # 'assume' still forces a block, but does not steal the question slot.
        decision = decide(spec_with(
            [
                {'field': 'period', 'consequence': 'ask'},
                {'field': 'employee', 'consequence': 'assume'},
            ],
            mutating_action='create',
        ))
        self.assertEqual(decision.ask_field, 'period')
        self.assertFalse(decision.can_proceed)

    def test_a_mix_of_context_and_assume_on_a_read(self):
        decision = decide(spec_with([
            {'field': 'location', 'consequence': 'context'},
            {'field': 'period', 'consequence': 'assume'},
        ]))
        self.assertTrue(decision.can_proceed)
        self.assertEqual(decision.assumed, ('period',))
