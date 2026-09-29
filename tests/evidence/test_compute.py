from django.test import SimpleTestCase

from agent.evidence.compute import Delta, delta, rank_declines


class DeltaTests(SimpleTestCase):

    def test_an_increase_is_up(self):
        result = delta(63.8, 58.2)
        self.assertEqual(result.direction, 'up')
        self.assertAlmostEqual(result.value, 5.6, places=5)

    def test_a_decrease_is_down(self):
        result = delta(58.2, 63.8)
        self.assertEqual(result.direction, 'down')
        self.assertAlmostEqual(result.value, -5.6, places=5)

    def test_no_change_is_flat(self):
        result = delta(50, 50)
        self.assertEqual(result.direction, 'flat')
        self.assertEqual(result.value, 0)

    def test_a_missing_current_value_is_not_a_delta(self):
        self.assertIsNone(delta(None, 50))

    def test_a_missing_previous_value_is_not_a_delta(self):
        """The case that matters most: a department with nothing to compare
        against must never be reported as unchanged."""
        self.assertIsNone(delta(50, None))

    def test_both_missing_is_not_a_delta(self):
        self.assertIsNone(delta(None, None))


class PhraseTests(SimpleTestCase):

    def test_up_is_signed_positive(self):
        self.assertEqual(Delta(5.6, 'up').phrase(), '+5.6')

    def test_down_is_signed_negative_not_double_signed(self):
        self.assertEqual(Delta(-5.6, 'down').phrase(), '-5.6')

    def test_flat_says_no_change(self):
        self.assertEqual(Delta(0, 'flat').phrase(), 'no change')

    def test_a_unit_is_appended(self):
        self.assertEqual(Delta(3, 'up').phrase('points'), '+3 points')

    def test_a_whole_number_is_not_printed_with_a_decimal(self):
        self.assertEqual(Delta(3.0, 'up').phrase(), '+3')


class RankDeclinesTests(SimpleTestCase):

    def test_the_worst_decline_sorts_first(self):
        ranked = rank_declines([
            ('Sales', 90, 85),        # improved
            ('Engineering', 40, 70),  # worst decline
            ('Ops', 60, 65),          # small decline
        ])
        self.assertEqual([label for label, _ in ranked],
                          ['Engineering', 'Ops', 'Sales'])

    def test_a_group_with_no_prior_value_sorts_last_not_first(self):
        """The failure this exists to prevent: a `None` delta sorting as if
        it were the most negative number, which would report a brand-new
        department as the worst decline in the company."""
        ranked = rank_declines([
            ('New Team', 40, None),
            ('Engineering', 40, 70),
        ])
        self.assertEqual([label for label, _ in ranked], ['Engineering', 'New Team'])
        self.assertIsNone(dict(ranked)['New Team'])

    def test_an_empty_list_is_empty_not_an_error(self):
        self.assertEqual(rank_declines([]), [])
