"""FigureCheck: does a finished reply's numbers match what backs it?

A new file, not an addition to test_grounding.py -- this task's own
constraints say never to edit that file (or test_routing.py) to make a new
feature pass, and FigureCheck is exactly that: new, shadow-only, and unrelated
to ClaimGate's own contract, which these tests must leave provably unchanged.
"""
from django.test import SimpleTestCase

from agent.evidence.record import EvidenceRecord
from agent.grounding import FigureCheck, collect_known_values


class NumbersInTests(SimpleTestCase):
    """Indirectly, through FigureCheck.unsupported with no known values --
    whatever it finds and cannot back is exactly what _numbers_in found."""

    def _found(self, text):
        return FigureCheck(known_values=()).unsupported(text)

    def test_a_plain_integer_is_found(self):
        self.assertEqual(self._found('There are 5703 present-days.'), (5703.0,))

    def test_a_percent_sign_is_dropped_from_the_value(self):
        self.assertEqual(self._found('Attendance is 61.5%.'), (61.5,))

    def test_a_thousands_separator_is_dropped(self):
        self.assertEqual(self._found('5,703 present-days.'), (5703.0,))

    def test_a_negative_delta_keeps_its_sign(self):
        self.assertEqual(self._found('Down -30.4 points.'), (-30.4,))

    def test_a_bare_year_is_never_a_figure(self):
        self.assertEqual(self._found('This happened in 2026.'), ())

    def test_an_iso_date_contributes_no_figures(self):
        self.assertEqual(self._found('Effective from 2026-09-20.'), ())

    def test_a_day_month_year_date_contributes_no_figures(self):
        self.assertEqual(self._found('Effective from 20 September 2026.'), ())

    def test_a_month_day_year_date_contributes_no_figures(self):
        self.assertEqual(self._found('Effective from September 20, 2026.'), ())

    def test_a_real_number_next_to_a_date_is_still_found(self):
        found = self._found('On 20 September 2026, attendance was 61.5%.')
        self.assertEqual(found, (61.5,))

    def test_repeated_figures_count_once(self):
        found = self._found('18 days remaining. You have 18 days remaining.')
        self.assertEqual(found, (18.0,))

    def test_no_numbers_at_all_is_empty(self):
        self.assertEqual(self._found('Hello, how can I help?'), ())


class KnownValuesToleranceTests(SimpleTestCase):

    def test_an_exact_match_is_supported(self):
        check = FigureCheck(known_values={61.5})
        self.assertEqual(check.unsupported('Attendance is 61.5%.'), ())

    def test_within_rounding_tolerance_is_supported(self):
        """The model rounds a more precise stored figure."""
        check = FigureCheck(known_values={61.53})
        self.assertEqual(check.unsupported('Attendance is 61.5%.'), ())

    def test_outside_tolerance_is_unsupported(self):
        check = FigureCheck(known_values={91.9})
        self.assertEqual(check.unsupported('Attendance is 61.5%.'), (61.5,))

    def test_a_transposed_figure_is_caught(self):
        """The exact failure mode this exists for: a real subject, a
        plausible-looking number, and it is simply the wrong one."""
        check = FigureCheck(known_values={61.5, 91.9})
        self.assertEqual(check.unsupported('Attendance this month is 65.1%.'), (65.1,))

    def test_several_unsupported_figures_are_all_returned_sorted(self):
        check = FigureCheck(known_values={100.0})
        self.assertEqual(check.unsupported('30.4 and then 5.1 and 20.'), (5.1, 20.0, 30.4))


class CollectKnownValuesTests(SimpleTestCase):

    def test_numbers_in_tool_text_are_known(self):
        values = collect_known_values(texts=['Attendance is 61.5% this month.'])
        self.assertIn(61.5, values)

    def test_numbers_in_the_users_own_message_are_known(self):
        values = collect_known_values(texts=['is it true I have 18 days left?'])
        self.assertIn(18.0, values)

    def test_numbers_in_evidence_values_are_known_even_if_never_printed(self):
        record = EvidenceRecord(provider='hr.attendance_summary', values={
            'totals': {'rate': 61.5, 'coverage': 82.0, 'present': 5703},
        })
        values = collect_known_values(evidence=[record])
        self.assertEqual(values, {61.5, 82.0, 5703.0})

    def test_numbers_in_evidence_coverage_are_known(self):
        record = EvidenceRecord(provider='hr.attendance_summary', values={}, coverage={'complete': 96.0})
        values = collect_known_values(evidence=[record])
        self.assertIn(96.0, values)

    def test_a_boolean_in_evidence_never_becomes_the_number_one(self):
        record = EvidenceRecord(provider='hr.attendance_summary', values={'needs_company': True})
        values = collect_known_values(evidence=[record])
        self.assertEqual(values, set())

    def test_a_derived_delta_printed_in_text_is_known_even_though_no_evidence_holds_it(self):
        """compute.delta()'s own output never appears in EvidenceRecord.values
        -- only in the tool's rendered text -- and this is the one thing that
        must still cover it."""
        record = EvidenceRecord(provider='hr.attendance_summary', values={'rate': 61.5})
        text = 'Attendance is 61.5% vs 91.9% (-30.4 points).'
        values = collect_known_values(texts=[text], evidence=[record])
        check = FigureCheck(values)
        self.assertEqual(check.unsupported(text), ())

    def test_nothing_given_is_an_empty_set(self):
        self.assertEqual(collect_known_values(), set())


class RealTurnShapeTests(SimpleTestCase):
    """The shape agent.loop actually builds this from: a tool's own text, the
    evidence it carried, and the user's message, all backing a reply that
    restates them correctly -- proving the pieces above compose, not just
    that each works alone."""

    def test_a_correct_reply_about_a_real_turn_is_fully_supported(self):
        tool_text = (
            'Attendance summary for this month vs the previous period -- '
            '61.5% vs 91.9% (-30.4 points); 5703 present-days vs 7525.'
        )
        record = EvidenceRecord(
            provider='hr.attendance_summary',
            values={'rate': 61.5, 'present': 5703, 'coverage': 82.0},
        )
        known = collect_known_values(
            texts=[tool_text, 'how does this months attendance compare to last month'],
            evidence=[record],
        )
        reply = "This month's attendance is 61.5%, down 30.4 points from last month."
        self.assertEqual(FigureCheck(known).unsupported(reply), ())

    def test_a_hallucinated_reply_about_a_real_turn_is_caught(self):
        tool_text = 'Attendance summary for this month -- 61.5%, 5703 present-days.'
        record = EvidenceRecord(provider='hr.attendance_summary', values={'rate': 61.5})
        known = collect_known_values(texts=[tool_text], evidence=[record])
        reply = "This month's attendance is 88.2%, well above target."
        self.assertEqual(FigureCheck(known).unsupported(reply), (88.2,))
