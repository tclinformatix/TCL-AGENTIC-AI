"""``lookup`` answers from the glossary, never from a guess."""
from django.test import SimpleTestCase

from agent.discovery.definitions import DEFINITIONS, lookup


class LookupTests(SimpleTestCase):
    def test_finds_a_term_by_its_key(self):
        self.assertIsNotNone(lookup('attendance_rate'))

    def test_finds_a_term_by_its_written_out_name(self):
        self.assertIsNotNone(lookup('attendance rate'))

    def test_finds_a_term_by_a_synonym(self):
        self.assertEqual(lookup('OT').term, 'overtime')

    def test_is_case_insensitive(self):
        self.assertEqual(lookup('NET SALARY').term, 'net salary')

    def test_an_unknown_term_returns_none(self):
        self.assertIsNone(lookup('total cosmic energy'))

    def test_empty_input_returns_none_rather_than_matching_everything(self):
        self.assertIsNone(lookup(''))
        self.assertIsNone(lookup(None))

    def test_does_not_fuzzy_match_a_typo(self):
        # 'overtim' must not silently resolve to 'overtime' -- see the
        # module docstring on why a glossary should never guess.
        self.assertIsNone(lookup('overtim'))

    def test_every_entry_has_a_traceable_source(self):
        for key, definition in DEFINITIONS.items():
            self.assertTrue(definition.source, f'{key} has no source')
