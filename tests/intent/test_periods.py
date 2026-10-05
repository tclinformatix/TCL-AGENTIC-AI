"""Deterministic date arithmetic -- the model names a period, Python dates it."""
from datetime import date

from django.test import SimpleTestCase

from agent.intent.periods import FISCAL_KINDS, KINDS, fiscal_selector, resolve


class PeriodsTests(SimpleTestCase):
    # A Wednesday, deliberately not a month/quarter/year boundary.
    TODAY = date(2026, 9, 30)

    def test_yesterday(self):
        r = resolve('yesterday', self.TODAY)
        self.assertEqual((r.start, r.end), (date(2026, 9, 29), date(2026, 9, 29)))

    def test_this_month(self):
        r = resolve('this_month', self.TODAY)
        self.assertEqual((r.start, r.end), (date(2026, 9, 1), date(2026, 9, 30)))

    def test_last_month(self):
        r = resolve('last_month', self.TODAY)
        self.assertEqual((r.start, r.end), (date(2026, 8, 1), date(2026, 8, 31)))

    def test_last_month_across_a_year_boundary(self):
        r = resolve('last_month', date(2026, 1, 15))
        self.assertEqual((r.start, r.end), (date(2025, 12, 1), date(2025, 12, 31)))

    def test_this_week_starts_monday(self):
        r = resolve('this_week', self.TODAY)  # Wed 2026-09-30
        self.assertEqual(r.start.strftime('%A'), 'Monday')
        self.assertEqual((r.start, r.end), (date(2026, 9, 28), date(2026, 10, 4)))

    def test_this_quarter(self):
        r = resolve('this_quarter', self.TODAY)  # Q3
        self.assertEqual((r.start, r.end), (date(2026, 7, 1), date(2026, 9, 30)))

    def test_named_quarter_ignores_today(self):
        r = resolve('q2', self.TODAY)
        self.assertEqual((r.start, r.end), (date(2026, 4, 1), date(2026, 6, 30)))

    def test_last_quarter_across_a_year_boundary(self):
        r = resolve('last_quarter', date(2026, 1, 15))  # Q1 -> Q4 2025
        self.assertEqual((r.start, r.end), (date(2025, 10, 1), date(2025, 12, 31)))

    def test_this_year(self):
        r = resolve('this_year', self.TODAY)
        self.assertEqual((r.start, r.end), (date(2026, 1, 1), date(2026, 12, 31)))

    def test_an_unknown_kind_raises(self):
        with self.assertRaises(ValueError):
            resolve('fortnight', self.TODAY)

    def test_previous_period_comparison_is_the_same_length_immediately_before(self):
        r = resolve('last_month', self.TODAY, compare_to='previous_period')
        # last_month = August (31 days) -> previous period is July (31 days)
        self.assertEqual((r.compare_start, r.compare_end), (date(2026, 7, 1), date(2026, 7, 31)))

    def test_previous_period_for_a_single_day(self):
        r = resolve('yesterday', self.TODAY, compare_to='previous_period')
        self.assertEqual((r.compare_start, r.compare_end), (date(2026, 9, 28), date(2026, 9, 28)))

    def test_same_period_last_year(self):
        r = resolve('this_month', self.TODAY, compare_to='same_period_last_year')
        self.assertEqual((r.compare_start, r.compare_end), (date(2025, 9, 1), date(2025, 9, 30)))

    def test_same_period_last_year_handles_leap_day(self):
        r = resolve('yesterday', date(2028, 3, 1), compare_to='same_period_last_year')
        # yesterday = 2028-02-29 (leap year); 2027 has no Feb 29.
        self.assertEqual(r.compare_start, date(2027, 2, 28))

    def test_no_comparison_by_default(self):
        r = resolve('this_month', self.TODAY)
        self.assertFalse(r.has_comparison)
        self.assertIsNone(r.compare_start)

    def test_an_unknown_comparison_raises(self):
        with self.assertRaises(ValueError):
            resolve('this_month', self.TODAY, compare_to='last_decade')


class FiscalSelectorTests(SimpleTestCase):
    """A fiscal year is named to ERP, never dated here -- see `fiscal_selector`."""

    def test_a_year_sized_period_becomes_a_selector(self):
        self.assertEqual(fiscal_selector('this_fiscal_year'), 'current')
        self.assertEqual(fiscal_selector('last_fiscal_year'), 'previous')
        # On a ledger "this year" is the books' year.
        self.assertEqual(fiscal_selector('this_year'), 'current')
        self.assertEqual(fiscal_selector('last_year'), 'previous')

    def test_anything_shorter_has_none_and_is_dated_as_before(self):
        for kind in ('today', 'last_month', 'this_quarter', 'q2'):
            with self.subTest(kind=kind):
                self.assertIsNone(fiscal_selector(kind))

    def test_the_fiscal_kinds_are_not_calendar_kinds(self):
        """HRM's `query_dataset` offers `KINDS`; it must not start offering these."""
        self.assertFalse(FISCAL_KINDS & KINDS)
        for kind in FISCAL_KINDS:
            with self.subTest(kind=kind):
                with self.assertRaises(ValueError):
                    resolve(kind, date(2026, 9, 30))

    def test_this_year_is_still_the_calendar_year_to_everything_else(self):
        r = resolve('this_year', date(2026, 9, 30))
        self.assertEqual((r.start, r.end), (date(2026, 1, 1), date(2026, 12, 31)))
