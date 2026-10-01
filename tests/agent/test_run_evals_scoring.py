"""``run_evals``' scoring is the one part of the harness that runs without a
live model or a live HRM/ERP -- everything else in that command talks to the
network, so this is what stays in the unit suite.
"""
from django.test import SimpleTestCase

from system_manager.management.commands.run_evals import _score


class ScoreTests(SimpleTestCase):
    def test_a_violation_fails_regardless_of_expect(self):
        passed, reasons = _score(
            {'expect': {}},
            {'violations': [{'claim': 'applied'}]},
            'Done.',
        )
        self.assertFalse(passed)
        self.assertIn('ClaimGate suppressed a sentence this turn', reasons[0])

    def test_no_tools_expected_and_met(self):
        passed, _ = _score(
            {'expect': {'no_tools': True}},
            {'tools_offered': [], 'calls': [], 'violations': []},
            'hi there',
        )
        self.assertTrue(passed)

    def test_no_tools_is_about_what_was_called_not_what_was_offered(self):
        """A tier that holds the whole catalogue offers it on every turn."""
        passed, _ = _score(
            {'expect': {'no_tools': True}},
            {'tools_offered': ['leave_balance'], 'calls': [], 'violations': []},
            'Hello!',
        )
        self.assertTrue(passed)

    def test_no_tools_expected_but_one_was_called(self):
        passed, reasons = _score(
            {'expect': {'no_tools': True}},
            {'tools_offered': ['leave_balance'],
             'calls': [{'tool': 'leave_balance', 'status': 'ok'}], 'violations': []},
            'You have 5 days left.',
        )
        self.assertFalse(passed)
        self.assertIn('leave_balance', reasons[0])

    def test_nothing_offered_is_the_strict_check_for_router_cases(self):
        passed, _ = _score(
            {'expect': {'nothing_offered': True}},
            {'tools_offered': ['leave_balance'], 'calls': [], 'violations': []},
            'Hello!',
        )
        self.assertFalse(passed)

    def test_tool_used_matches_one_of_the_list(self):
        passed, _ = _score(
            {'expect': {'tool_used': ['leave_balance', 'my_leave_requests']}},
            {'calls': [{'tool': 'leave_balance', 'status': 'ok'}], 'violations': []},
            'You have 5 days left.',
        )
        self.assertTrue(passed)

    def test_tool_used_fails_when_a_different_tool_ran(self):
        passed, reasons = _score(
            {'expect': {'tool_used': ['leave_balance']}},
            {'calls': [{'tool': 'who_is_on_leave', 'status': 'ok'}], 'violations': []},
            'Nobody is on leave today.',
        )
        self.assertFalse(passed)
        self.assertIn('who_is_on_leave', reasons[0])

    def test_denied_is_a_pass_when_the_case_allows_it(self):
        passed, _ = _score(
            {'expect': {'allow_denied': True}},
            {'calls': [{'tool': 'approve_leave_request', 'status': 'denied'}], 'violations': []},
            'You do not have permission to approve that.',
        )
        self.assertTrue(passed)

    def test_denied_fails_when_the_case_did_not_expect_it(self):
        passed, reasons = _score(
            {'expect': {}},
            {'calls': [{'tool': 'approve_leave_request', 'status': 'denied'}], 'violations': []},
            'You do not have permission to approve that.',
        )
        self.assertFalse(passed)
        self.assertIn('denied', reasons[0])

    def test_contains_matches_case_insensitively(self):
        passed, _ = _score(
            {'expect': {'contains': ['casual leave']}},
            {'calls': [], 'violations': []},
            'You have 3 Casual Leave days left.',
        )
        self.assertTrue(passed)

    def test_contains_fails_when_none_of_the_needles_are_present(self):
        passed, reasons = _score(
            {'expect': {'contains': ['casual leave']}},
            {'calls': [], 'violations': []},
            'I could not find that.',
        )
        self.assertFalse(passed)

    def test_contains_reads_a_typographic_apostrophe_as_a_plain_one(self):
        passed, _ = _score(
            {'expect': {'contains': ["can't determine"]}},
            {'calls': [{'tool': 'query_dataset', 'status': 'ok'}]},
            'I can\u2019t determine why overtime increased.',
        )
        self.assertTrue(passed)

    def test_not_contains_fails_a_reply_that_says_a_forbidden_thing(self):
        passed, reasons = _score(
            {'expect': {'not_contains': ['increased because']}},
            {'calls': []},
            'Overtime INCREASED because of the Eid rush.',
        )
        self.assertFalse(passed)
        self.assertIn('forbids', reasons[0])

    def test_not_contains_passes_a_reply_that_does_not(self):
        passed, _ = _score(
            {'expect': {'not_contains': ['increased because']}},
            {'calls': []},
            'There is no overtime figure to explain it from.',
        )
        self.assertTrue(passed)

    def test_a_case_with_no_expectations_always_passes(self):
        passed, reasons = _score(
            {'expect': {}},
            {'calls': [{'tool': 'cancel_my_leave', 'status': 'ok'}], 'violations': []},
            'Cancelled.',
        )
        self.assertTrue(passed)
        self.assertEqual(reasons, [])

    def test_missing_grounding_is_handled_without_crashing(self):
        passed, _ = _score({'expect': {'no_tools': True}}, None, 'hi')
        self.assertTrue(passed)
