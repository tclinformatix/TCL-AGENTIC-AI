"""``find`` generalises the router's own scoring over any kind of entry."""
from django.test import SimpleTestCase

from agent.discovery.catalogue import Entry
from agent.discovery.search import find, find_capability, score_entry


def entry(name, summary='', synonyms=()):
    return Entry(kind='tool', name=name, summary=summary, synonyms=synonyms)


class ScoreEntryTests(SimpleTestCase):
    def test_a_phrase_synonym_beats_a_single_word_match(self):
        phrase_entry = entry('who_is_on_leave', synonyms=('who is on leave',))
        word_entry = entry('leave_balance', synonyms=('leave',))
        terms = ['who', 'is', 'on', 'leave', 'today']
        text = 'who is on leave today'
        self.assertGreater(
            score_entry(phrase_entry, terms, text),
            score_entry(word_entry, terms, text),
        )

    def test_no_overlap_scores_zero(self):
        e = entry('leave_balance', summary='your leave balance', synonyms=('leave',))
        self.assertEqual(score_entry(e, ['weather', 'today'], 'weather today'), 0)

    def test_a_single_word_synonym_must_match_a_term_exactly(self):
        e = entry('extra_hours_paid', synonyms=('OT',))
        self.assertEqual(score_entry(e, ['overtime'], 'overtime'), 0)
        self.assertGreater(score_entry(e, ['ot'], 'ot'), 0)

    def test_name_words_score_above_summary_words(self):
        name_entry = entry('overtime', summary='a payroll component')
        summary_entry = entry('payslip', summary='shows overtime and bonuses')
        terms = ['overtime']
        self.assertGreater(
            score_entry(name_entry, terms, 'overtime'),
            score_entry(summary_entry, terms, 'overtime'),
        )


class FindTests(SimpleTestCase):
    def test_only_matches_above_the_noise_floor_are_returned(self):
        entries = [
            entry('leave_balance', synonyms=('leave balance',)),
            entry('unrelated_tool', summary='something about projects'),
        ]
        result = find(entries, 'what is my leave balance')
        self.assertEqual([e.name for e in result], ['leave_balance'])

    def test_an_empty_result_means_nothing_in_the_catalogue_matches(self):
        entries = [entry('leave_balance', synonyms=('leave balance',))]
        self.assertEqual(find(entries, 'why did overtime increase'), [])

    def test_best_match_first(self):
        entries = [
            entry('generic', summary='leave is mentioned once here'),
            entry('leave_balance', synonyms=('leave balance',)),
        ]
        result = find(entries, 'what is my leave balance')
        self.assertEqual(result[0].name, 'leave_balance')

    def test_limit_caps_the_result(self):
        entries = [
            entry('a', synonyms=('leave balance',)),
            entry('b', synonyms=('leave balance',)),
            entry('c', synonyms=('leave balance',)),
        ]
        result = find(entries, 'leave balance', limit=2)
        self.assertEqual(len(result), 2)


class FindCapabilityTests(SimpleTestCase):
    def test_delegates_to_find_with_a_default_cap(self):
        entries = [entry('leave_balance', synonyms=('leave balance',))]
        self.assertEqual(
            [e.name for e in find_capability('leave balance', entries)],
            ['leave_balance'],
        )
