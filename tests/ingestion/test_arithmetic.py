"""The arithmetic gate, against the real Purbachal BOQ figures.

This is what makes a transcribed BOQ trustworthy, so it is tested on the
document it was designed for rather than on invented numbers. Every figure
below is copied from `BOQ (1).pdf` -- the LGED PC girder bridge BOQ for the
Purbachal 300ft Expressway to Madani Avenue road improvement project.

The property under test: `quantity x rate == amount` is a statement about three
*separate* readings of a scanned table, so when it holds all three were
near-certainly read right, and when it fails at least one was not. The gate
must flag, never repair -- these are figures somebody gets paid against.
"""
from decimal import Decimal

from django.test import SimpleTestCase

from agent.ingestion import arithmetic as a


class ToDecimalTests(SimpleTestCase):
    """What a model actually emits reading a Bangladeshi BOQ."""

    def test_grouped_digits(self):
        self.assertEqual(a.to_decimal('4,129,867.66'), Decimal('4129867.66'))

    def test_taka_prefixes(self):
        self.assertEqual(a.to_decimal('Tk. 4,728.82'), Decimal('4728.82'))
        self.assertEqual(a.to_decimal('৳500'), Decimal('500'))

    def test_a_dash_is_nil_not_zero(self):
        """Item 10 of Bill-01, "Construction of Steel Cofferdam", has a dash in
        every numeric column. That is "not applicable", and turning it into a
        rate of zero would put a free cofferdam in somebody's budget."""
        self.assertIsNone(a.to_decimal('-'))
        self.assertIsNone(a.to_decimal('—'))
        self.assertIsNone(a.to_decimal(''))

    def test_unreadable_is_none_not_zero(self):
        self.assertIsNone(a.to_decimal('four thousand'))

    def test_accounting_negatives(self):
        self.assertEqual(a.to_decimal('(1,234.00)'), Decimal('-1234.00'))


class RowCheckTests(SimpleTestCase):

    def test_a_correct_line_passes(self):
        """Bill-01 item 2: 800mm boring, 873.34 m @ 4,728.82."""
        flag, note, _ = a.check_row({
            'quantity': '873.34', 'rate': '4,728.82', 'amount': '4,129,867.66',
        })
        self.assertEqual(flag, a.OK)
        self.assertEqual(note, '')

    def test_a_misread_digit_is_caught(self):
        """The failure this exists for: 4,728.82 read as 4,723.82. The line
        still looks entirely plausible on its own."""
        flag, note, _ = a.check_row({
            'quantity': '873.34', 'rate': '4,723.82', 'amount': '4,129,867.66',
        })
        self.assertEqual(flag, a.AMOUNT_MISMATCH)
        self.assertIn('4,129,867.66', note)

    def test_a_mismatch_is_never_repaired(self):
        """`computed` stays None on a mismatch, so nothing downstream can
        quietly substitute our arithmetic for the contract's figure."""
        _flag, _note, computed = a.check_row({
            'quantity': '10', 'rate': '10', 'amount': '999',
        })
        self.assertIsNone(computed)

    def test_a_missing_amount_is_derived_the_way_erp_derives_it(self):
        """Not a repair: ERP's BOQ item serializer computes estimated_cost
        from quantity x rate when it is left blank, so this is the same rule
        applied earlier."""
        flag, _note, computed = a.check_row({
            'quantity': '1235.87', 'rate': '17430.89', 'amount': None,
        })
        self.assertEqual(flag, a.OK)
        self.assertEqual(computed, Decimal('1235.87') * Decimal('17430.89'))

    def test_an_unpriced_line_is_not_a_fault(self):
        """The second sample BOQ has no rates at all. That is a client who has
        not priced it yet, not a reading failure."""
        flag, note, _ = a.check_row({
            'quantity': '873.34', 'rate': None, 'amount': None,
        })
        self.assertEqual(flag, a.NO_RATE)
        self.assertEqual(note, '')

    def test_an_amount_with_no_quantity_cannot_be_checked(self):
        flag, note, _ = a.check_row({
            'quantity': None, 'rate': None, 'amount': '38,651.35',
        })
        self.assertEqual(flag, a.UNVERIFIED)
        self.assertIn('could not check', note.lower())


class PrintedPrecisionTests(SimpleTestCase):
    """The tolerance is derived from how the document prints its figures."""

    def test_decimals_are_read_off_the_text_not_the_number(self):
        """`Decimal('39.396')` has already thrown away the claim that matters:
        that the true value is within 0.0005 of it."""
        self.assertEqual(a.decimals('39.396'), 3)
        self.assertEqual(a.decimals('3,595.00'), 2)
        self.assertEqual(a.decimals('49'), 0)

    def test_a_float_makes_no_claim_about_its_precision(self):
        """A number from a spreadsheet cell was never printed, so there is no
        printed precision to propagate."""
        self.assertIsNone(a.decimals(39.396))

    def test_half_ulp_is_half_the_last_printed_place(self):
        self.assertEqual(a.half_ulp('39.396'), Decimal('0.0005'))
        self.assertEqual(a.half_ulp('3595.00'), Decimal('0.005'))


class ToleranceTests(SimpleTestCase):
    """Measured against the real document, and pinned both ways: no false
    alarms on its rounding, and a misread digit still caught."""

    #: Real Bill-01 lines. Every one of these fails an exact check and none of
    #: them is wrong -- see the module docstring.
    REAL_LINES = (
        ('4.07.01.03.02', '873.34', '4728.82', '4129867.66'),
        ('4.07.01.03.04', '1210.69', '7604.17', '9206315.39'),
        ('4.07.05', '1235.87', '17430.89', '21542251.65'),
        ('3.11.05.3', '130.97', '124840.00', '16350412.65'),
        ('3.11.06', '39.396', '3595.00', '141627.08'),
        ('4.07.26', '49.00', '1717.92', '84178.08'),
        ('4.07.23.7', '1.00', '465392.07', '465392.07'),
    )

    def test_every_real_line_passes(self):
        """Zero false positives on the document this was built for. A gate that
        flags most of a real BOQ is one nobody will read."""
        for code, quantity, rate, amount in self.REAL_LINES:
            with self.subTest(code=code):
                flag, note, _ = a.check_row({
                    'quantity': quantity, 'rate': rate, 'amount': amount,
                })
                self.assertEqual(flag, a.OK, note)

    def test_the_tightest_real_line_is_genuinely_tight(self):
        """3.11.06 misses by 1.54 against a budget of 2.00. The check is not
        passing it by being loose -- it is passing because 39.396 really can be
        39.39558."""
        budget = a.product_tolerance('39.396', '3595.00', '141627.08')
        gap = abs(Decimal('39.396') * Decimal('3595.00') - Decimal('141627.08'))
        self.assertLess(gap, budget)
        self.assertLess(budget, Decimal('2.1'))

    def test_a_misread_rate_digit_is_caught_with_room_to_spare(self):
        """4,728.82 read as 4,723.82: out by 4,366.70 against a budget of
        27.99, so it is caught by a factor of over a hundred."""
        flag, note, _ = a.check_row({
            'quantity': '873.34', 'rate': '4723.82', 'amount': '4129867.66',
        })
        self.assertEqual(flag, a.AMOUNT_MISMATCH)
        self.assertIn('4,129,867.66', note)

    def test_a_lost_decimal_point_is_caught(self):
        flag, _note, _ = a.check_row({
            'quantity': '873.34', 'rate': '472.882', 'amount': '4129867.66',
        })
        self.assertEqual(flag, a.AMOUNT_MISMATCH)

    def test_the_budget_scales_with_the_figures_rather_than_being_shared(self):
        """The whole advantage over a flat tolerance: a big line gets a big
        budget and a small line gets a small one, so neither is judged by the
        other's noise."""
        small = a.product_tolerance('39.396', '3595.00', '141627.08')
        large = a.product_tolerance('1235.87', '17430.89', '21542251.65')
        self.assertLess(small, Decimal('3'))
        self.assertGreater(large, Decimal('90'))

    def test_figures_with_no_printed_precision_fall_back(self):
        self.assertIsNone(a.product_tolerance(39.396, 3595.0, 141627.08))
        self.assertTrue(a.close_enough(Decimal('1.000'), Decimal('1.005')))
        self.assertFalse(a.close_enough(Decimal('1.00'), Decimal('2.00')))


class SummaryTests(SimpleTestCase):

    def _bill_one_sample(self):
        """Four real Bill-01 lines, one of them deliberately corrupted."""
        return a.check_rows([
            {'item_code': '4.07.01.03.02', 'quantity': '873.34',
             'rate': '4728.82', 'amount': '4129867.66'},
            {'item_code': '4.07.01.03.04', 'quantity': '1210.69',
             'rate': '7604.17', 'amount': '9206315.39'},
            {'item_code': '4.07.05', 'quantity': '1235.87',
             'rate': '17430.89', 'amount': '21542251.65'},
            {'item_code': '4.05.09.02', 'quantity': None,
             'rate': None, 'amount': None},
        ])

    def test_the_total_excludes_rows_that_failed_the_check(self):
        """The most dangerous number this system could produce is a total that
        silently includes a line known to be misread."""
        rows = a.check_rows([
            {'quantity': '10', 'rate': '10', 'amount': '100'},
            {'quantity': '10', 'rate': '10', 'amount': '999'},
        ])
        summary = a.summarise(rows)
        self.assertEqual(summary['total'], '100.00')
        self.assertEqual(summary['needs_review'], 1)

    def test_counts_separate_unpriced_from_unreadable(self):
        summary = a.summarise(self._bill_one_sample())
        self.assertEqual(summary['line_count'], 4)
        self.assertEqual(summary['unpriced'], 1)
        self.assertEqual(summary['needs_review'], 0)
        self.assertEqual(summary['total'], '34878434.70')

    def test_rows_are_not_mutated(self):
        original = [{'quantity': '10', 'rate': '10', 'amount': '100'}]
        a.check_rows(original)
        self.assertNotIn('flag', original[0])


class StatedTotalTests(SimpleTestCase):
    """The one error per-row checking cannot see: a page that was never read."""

    def test_two_paise_between_the_summary_and_the_last_page_is_tolerated(self):
        """Page 1 says 257,317,181.50; page 18 says 257,317,181.52."""
        rows = a.check_rows([
            {'quantity': '1.00', 'rate': '257317181.52',
             'amount': '257317181.52'},
        ])
        verdict = a.check_against_stated_total(rows, '257,317,181.50')
        self.assertEqual(verdict['flag'], a.OK)

    def test_agreement_with_the_summary_page(self):
        rows = a.check_rows([
            {'quantity': '1', 'rate': '69354375.28', 'amount': '69354375.28'},
        ])
        verdict = a.check_against_stated_total(rows, '69,354,375.28')
        self.assertEqual(verdict['flag'], a.OK)

    def test_a_missed_page_shows_up_as_a_total_mismatch(self):
        """Every line read is internally consistent; the document still says a
        bigger number, because Bill-02 was never reached."""
        rows = a.check_rows([
            {'quantity': '1', 'rate': '69354375.28', 'amount': '69354375.28'},
        ])
        verdict = a.check_against_stated_total(rows, '257,317,181.50')
        self.assertEqual(verdict['flag'], a.TOTAL_MISMATCH)
        self.assertIn('missed', verdict['note'])
        self.assertEqual(verdict['stated'], '257317181.50')

    def test_no_stated_total_is_not_a_failure(self):
        self.assertIsNone(a.check_against_stated_total([], None))
