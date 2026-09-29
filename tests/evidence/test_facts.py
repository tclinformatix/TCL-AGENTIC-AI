from django.test import SimpleTestCase

from agent.evidence.facts import build_facts
from agent.evidence.record import EvidenceRecord


def _record(values):
    return EvidenceRecord(provider='attendance.summary', values=values)


class BuildFactsTests(SimpleTestCase):

    def test_a_scalar_becomes_a_labelled_fact(self):
        facts = build_facts([_record({'rate': 63.8})])
        self.assertEqual(facts, [{'label': 'Rate', 'value': '63.8'}])

    def test_an_underscored_key_is_titled_on_the_first_word_only(self):
        facts = build_facts([_record({'on_leave': 4})])
        self.assertEqual(facts[0]['label'], 'On leave')

    def test_a_nested_dict_is_skipped(self):
        facts = build_facts([_record({'coverage': {'expected': 10, 'actual': 8}})])
        self.assertEqual(facts, [])

    def test_a_list_is_skipped(self):
        facts = build_facts([_record({'watchlist': [1, 2, 3]})])
        self.assertEqual(facts, [])

    def test_needs_company_is_never_a_fact(self):
        """A structural flag, not a figure -- would otherwise pass the scalar
        check below since it is a bool."""
        facts = build_facts([_record({'needs_company': True, 'rate': 50})])
        self.assertEqual(facts, [{'label': 'Rate', 'value': 50}])

    def test_a_float_with_a_long_tail_is_rounded_for_display(self):
        """The same class of bug `payroll.periods`'s live compare fix caught
        -- a raw subtraction artifact must never reach the user verbatim."""
        facts = build_facts([_record({'change': 28.153000000000002})])
        self.assertEqual(facts[0]['value'], '28.15')

    def test_a_blank_string_is_not_a_fact(self):
        facts = build_facts([_record({'note': '   '})])
        self.assertEqual(facts, [])

    def test_facts_from_multiple_records_keep_their_own_order(self):
        facts = build_facts([_record({'rate': 63.8}), _record({'rate': 82.1})])
        self.assertEqual([f['value'] for f in facts], ['63.8', '82.1'])

    def test_a_boolean_figure_reads_as_yes_no_not_true_false(self):
        facts = build_facts([_record({'available': False, 'flagged': True})])
        self.assertEqual(facts, [{'label': 'Flagged', 'value': 'Yes'}])

    def test_no_records_is_no_facts(self):
        self.assertEqual(build_facts([]), [])
