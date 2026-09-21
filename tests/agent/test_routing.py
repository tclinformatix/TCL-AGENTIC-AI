"""Which tools reach the model, for the questions people actually ask.

The router is not a safety mechanism -- it narrows a list
:mod:`agent.capabilities` has already made safe -- so nothing here is about
permissions. It is about the thing that degrades silently as a catalogue grows:
on the minimal tier the model sees **four** tools, and a dozen of the fourteen
are about leave. If "leave" is all the router has to go on, the tie is broken
alphabetically and a question about somebody's balance is answered by the tool
that applies for leave.

That failure has no error, no log line and no test unless it has this one. It
looks like the model being stupid, and the instinct is to blame the model.

So this file asserts the routing for a list of real questions, one per tool,
and asserts the *first* choice rather than mere presence -- a tool ranked fourth
of four is one new tool away from not being offered at all.
"""
from django.test import SimpleTestCase

from agent.budget import BUDGETS, Tier
from agent.tools import router
from agent.tools.registry import all_specs

MINIMAL = BUDGETS[Tier.MINIMAL]

#: ``question -> the tool that should answer it``. Every tool in the leave
#: catalogue appears at least once. When a tool is added, add its question here;
#: when one stops being first for its own question, something it collides with
#: needs a sharper phrase.
QUESTIONS = {
    'how many leave days do i have left': 'leave_balance',
    'what is my leave balance': 'leave_balance',
    'apply 3 days casual leave from 5 october': 'apply_for_leave',
    'i want to take leave next week': 'apply_for_leave',
    'can i have a day off on friday': 'apply_for_leave',
    'what leave have i applied for': 'my_leave_requests',
    'was my leave approved': 'my_leave_requests',
    'cancel my leave request': 'cancel_my_leave',
    'what kinds of leave can i take': 'leave_types',
    'what is waiting for me to approve': 'pending_leave_approvals',
    'approve rahims leave': 'approve_leave_request',
    'reject that leave request': 'reject_leave_request',
    'approve all my pending leave': 'bulk_leave_decision',
    'who is on leave today': 'who_is_on_leave',
    'who is off tomorrow': 'who_is_on_leave',
    'which leaves are pending': 'team_leave_requests',
    'apply leave for TCL10104 on behalf of him': 'apply_leave_for_employee',
    'how many people are absent today': 'attendance_today',
}


class RoutingTests(SimpleTestCase):

    def setUp(self):
        # The real catalogue, not a fixture. A fixture would keep passing while
        # the thing it stands for got worse.
        self.specs = all_specs()

    def _first(self, question):
        chosen = router.select(
            self.specs, question, MINIMAL,
            default_names=('leave_balance', 'my_leave_requests'),
        )
        return chosen[0].name if chosen else None

    def test_every_question_reaches_its_tool_first(self):
        wrong = {
            question: (expected, self._first(question))
            for question, expected in QUESTIONS.items()
            if self._first(question) != expected
        }
        self.assertEqual(wrong, {}, f'{len(wrong)} question(s) routed wrongly')

    def test_the_minimal_tier_really_is_the_hard_case(self):
        """If this ever fails, the assertions above have stopped being a test.

        They are only meaningful while the catalogue is bigger than what a
        minimal-tier model is shown -- otherwise `select` short-circuits and
        returns everything, and every question "routes correctly" by default.
        """
        self.assertGreater(len(self.specs), MINIMAL.max_tools)

    def test_a_question_about_nothing_gets_the_defaults(self):
        chosen = router.select(
            self.specs, 'hello there', MINIMAL,
            default_names=('leave_balance', 'my_leave_requests'),
        )
        self.assertEqual(
            sorted(spec.name for spec in chosen),
            ['leave_balance', 'my_leave_requests'],
        )

    def test_a_follow_up_keeps_the_tool_it_was_about(self):
        """"And last month?" carries none of the words that chose the tool."""
        chosen = router.select(
            self.specs, 'and last month?', MINIMAL,
            recent_names=('my_leave_requests',),
            default_names=('leave_balance',),
        )
        self.assertIn('my_leave_requests', [spec.name for spec in chosen])
