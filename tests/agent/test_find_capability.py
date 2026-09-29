"""``find_capability``: the model's own way to search instead of guess."""
from django.test import SimpleTestCase

from agent.tools.catalog.discovery import _find_capability
from agent.tools.registry import Scope, ToolSpec
from agent.tools.results import Status


class Caps:
    """A stand-in for agent.capabilities.Capabilities -- only `.allowed` matters here."""
    def __init__(self, allowed):
        self.allowed = allowed


class Context:
    def __init__(self, capabilities):
        self.capabilities = capabilities


def a_spec(name='leave_balance', summary='Show your leave balance', triggers=(), phrases=()):
    return ToolSpec(
        name=name, description=summary, parameters={'type': 'object', 'properties': {}},
        handler=lambda *a, **k: None, summary=summary, scope=Scope.SELF,
        triggers=triggers, phrases=phrases,
    )


class FindCapabilityTests(SimpleTestCase):
    def test_an_empty_query_is_invalid(self):
        result = _find_capability({'query': ''}, Context(Caps([a_spec()])))
        self.assertEqual(result.status, Status.INVALID)

    def test_a_matching_tool_is_found(self):
        result = _find_capability(
            {'query': 'leave balance'}, Context(Caps([a_spec(phrases=('leave balance',))])),
        )
        self.assertEqual(result.status, Status.OK)
        self.assertIn('leave_balance', result.text)
        self.assertIn('leave_balance', result.data['tool_matches'])

    def test_a_matching_definition_is_found_without_being_a_tool_match(self):
        result = _find_capability({'query': 'net salary'}, Context(Caps([])))
        self.assertEqual(result.status, Status.OK)
        self.assertIn('net_salary', result.data['matches'])
        self.assertEqual(result.data['tool_matches'], [])

    def test_nothing_matching_is_reported_as_empty_not_invalid(self):
        result = _find_capability(
            {'query': 'quantum flux capacitor'}, Context(Caps([a_spec()])),
        )
        self.assertEqual(result.status, Status.EMPTY)

    def test_only_searches_what_this_caller_may_use(self):
        # A tool the caller does not hold must never surface here -- this is
        # not a way to discover an ability you do not have.
        result = _find_capability(
            {'query': 'approve leave'},
            Context(Caps([a_spec(name='leave_balance', phrases=('leave balance',))])),
        )
        self.assertNotIn('approve_leave_request', result.data.get('matches', []))

    def test_the_instruction_to_say_it_cannot_be_done_is_for_the_model_not_the_user(self):
        result = _find_capability({'query': 'time travel'}, Context(Caps([])))
        self.assertNotIn('Say plainly', result.text)
        self.assertIn('Say plainly', result.note)

    def test_no_capabilities_on_the_context_is_handled_without_crashing(self):
        result = _find_capability({'query': 'net salary'}, Context(None))
        self.assertEqual(result.status, Status.OK)
