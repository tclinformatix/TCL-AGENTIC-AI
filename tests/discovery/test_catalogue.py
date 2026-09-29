"""Adapting existing things (ToolSpec, Definition) into one common Entry shape."""
from django.test import SimpleTestCase

from agent.discovery.catalogue import build, dataset_entries, definition_entries, tool_entries
from agent.discovery.definitions import Definition
from agent.tools.registry import Scope, ToolSpec


def a_spec(name='leave_balance', triggers=('leave', 'balance'), phrases=('leave balance',),
           mutating=False):
    return ToolSpec(
        name=name, description=f'{name} description', parameters={'type': 'object', 'properties': {}},
        handler=lambda *a, **k: None, summary=f'{name} summary', scope=Scope.SELF,
        triggers=triggers, phrases=phrases, mutating=mutating,
    )


class ToolEntriesTests(SimpleTestCase):
    def test_one_entry_per_spec(self):
        entries = tool_entries([a_spec('leave_balance'), a_spec('who_is_on_leave')])
        self.assertEqual([e.name for e in entries], ['leave_balance', 'who_is_on_leave'])

    def test_triggers_and_phrases_both_become_synonyms(self):
        entries = tool_entries([a_spec()])
        self.assertIn('leave', entries[0].synonyms)
        self.assertIn('leave balance', entries[0].synonyms)

    def test_mutating_carries_over(self):
        entries = tool_entries([a_spec(mutating=True)])
        self.assertTrue(entries[0].mutating)

    def test_the_spec_itself_rides_along_as_ref(self):
        spec = a_spec()
        entries = tool_entries([spec])
        self.assertIs(entries[0].ref, spec)

    def test_kind_is_always_tool(self):
        entries = tool_entries([a_spec()])
        self.assertEqual(entries[0].kind, 'tool')


class DefinitionEntriesTests(SimpleTestCase):
    def test_one_entry_per_definition(self):
        definitions = {'overtime': Definition(term='overtime', explanation='x', source='y')}
        entries = definition_entries(definitions)
        self.assertEqual(entries[0].kind, 'definition')
        self.assertEqual(entries[0].name, 'overtime')

    def test_synonyms_include_the_term_and_its_own_synonyms(self):
        definitions = {
            'overtime': Definition(term='overtime', explanation='x', source='y', synonyms=('OT',)),
        }
        entries = definition_entries(definitions)
        self.assertIn('overtime', entries[0].synonyms)
        self.assertIn('OT', entries[0].synonyms)

    def test_a_definition_is_never_mutating(self):
        definitions = {'x': Definition(term='x', explanation='x', source='y')}
        self.assertFalse(definition_entries(definitions)[0].mutating)


class DatasetEntriesTests(SimpleTestCase):
    def test_empty_until_phase_3(self):
        self.assertEqual(dataset_entries(), [])


class BuildTests(SimpleTestCase):
    def test_combines_tools_and_definitions(self):
        entries = build(
            [a_spec('leave_balance')],
            {'overtime': Definition(term='overtime', explanation='x', source='y')},
        )
        kinds = {e.kind for e in entries}
        self.assertEqual(kinds, {'tool', 'definition'})
        self.assertEqual(len(entries), 2)
