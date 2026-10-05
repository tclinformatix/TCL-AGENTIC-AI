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

    # ERP. These share almost no vocabulary with leave, so the risk here is not
    # collision with the leave tools -- it is collision with each other:
    # "project", "boq" and "budget" all appear in every one of these questions.
    # What separates them is the phrases.
    'what projects do we have': 'find_project',
    'find the purbachal bridge project': 'find_project',
    'which project is the madani avenue one': 'find_project',
    'what works are under that project': 'project_works',
    'list the work packages': 'project_works',
    'what is in the boq': 'boq_summary',
    'show me the bill of quantities': 'boq_summary',
    'what is the boq total': 'boq_summary',
    'how much is budgeted for that item': 'budget_status',
    'is the budget over budget': 'budget_status',
    'what is the budget status': 'budget_status',
    'read this boq and set it up': 'import_boq_document',
    'import the boq from this pdf': 'import_boq_document',
    'make a budget for that boq item': 'build_budget',
    'cost this item and see if it fits': 'build_budget',
    # Asking about a budget and asking for one both start with the same word.
    'budget the rcc pile line in BOQH-1': 'build_budget',
    'what is the budget for the foundation work': 'budget_status',
    'create a project for the purbachal bridge': 'create_project',
    'set up a new project': 'create_project',
    'add a work called foundation to that project': 'create_project_work',
    'create an empty boq for that work': 'create_boq_header',
    'add a line item to the boq for CE2E': 'create_boq_item',
    'add a boq item under the purbachal project': 'create_boq_item',
    # The four inventory questions users were given wrong answers to.
    'how much i have stock in the JS.R warehouse?': 'list_stock_balance',
    'what is in the JS.R warehouse': 'list_stock_balance',
    'what is the total item for Tanvir Constructions Limited?': 'list_items',
    'how many items do we have': 'list_items',
    'how many stock transfer entry available in the list': 'list_stock_transfers',
    'how many material issues are there': 'list_material_issues',
    'how many requisitions are pending': 'list_requisitions',
    'Create Materials issue': 'create_material_issue',
    'create a material issue for the purbachal project': 'create_material_issue',
    'what is the stock position': 'query_erp_dataset',
}


#: Messages that are not requests for anything in HRM or ERP. A person opens a
#: conversation with one of these far more often than with a well-formed
#: question, so this is the common case rather than an edge one.
SMALL_TALK = (
    'hello', 'hi', 'hey', 'hey there', 'good morning', 'good afternoon',
    'thanks', 'thanks!', 'thank you', 'cheers', 'bye', 'goodbye',
    'who are you?', 'what can you do?', 'how are you?', 'are you there?',
    'can you help me?', 'help', 'yes', 'no', 'nice',
)


class RoutingTests(SimpleTestCase):

    def setUp(self):
        # The real catalogue, not a fixture. A fixture would keep passing while
        # the thing it stands for got worse.
        self.specs = all_specs()

    def _first(self, question):
        chosen = router.select(self.specs, question, MINIMAL)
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

    def test_a_message_about_nothing_gets_no_tools_at_all(self):
        """Not a default set. This is the fix for "hello" being answered with
        the user's leave balance.

        A small model treats an offered tool as an instruction to use it, so a
        fallback tool is not a safety net -- it is a guess that gets executed.
        Everything in SMALL_TALK below is a real message a person sends an
        assistant, and none of them is a request for anything in HRM."""
        for message in SMALL_TALK:
            with self.subTest(message=message):
                self.assertEqual(
                    router.select(self.specs, message, MINIMAL), [],
                    f'{message!r} put a tool in front of the model',
                )

    def test_no_filler_word_reaches_a_tool_that_writes(self):
        """The dangerous half of the same bug.

        "ok" was a declared trigger on `approve_leave_request`, and "hi"
        scored against `bulk_leave_decision` because a bare `in` against the
        summary is a substring test and "this" contains "hi". Either one put a
        tool that changes somebody's leave in front of a model that calls what
        it is offered.
        """
        for message in SMALL_TALK + ('ok', 'okay', 'sure', 'right', 'got it'):
            with self.subTest(message=message):
                writes = [
                    spec.name for spec in router.select(self.specs, message, MINIMAL)
                    if spec.mutating
                ]
                self.assertEqual(writes, [], f'{message!r} offered {writes}')

    def test_a_follow_up_keeps_the_tool_it_was_about(self):
        """"And last month?" carries none of the words that chose the tool."""
        chosen = router.select(
            self.specs, 'and last month?', MINIMAL,
            recent_names=('my_leave_requests',),
        )
        self.assertIn('my_leave_requests', [spec.name for spec in chosen])


class NoToolsPromptTests(SimpleTestCase):
    """What the model is told on a turn with no tools.

    Now that a message matching nothing gets no tools, this block is what the
    assistant answers "hello" from -- so its wording stopped being an edge case
    and became the most-read paragraph in the prompt.

    It has to do two things that pull against each other: stop the model
    answering a data question from memory, and stop it volunteering that it
    cannot reach the system. The second matters because it is not true. The
    tools are absent from *this* message because this message did not ask for
    anything; a message that does ask gets them. An assistant that answers
    "what can you do?" with "I'm currently unable to access the system" has
    told the user something false about itself, and they will not ask again.
    """

    def _block(self, offered=()):
        from agent.budget import BUDGETS, Tier
        from agent.capabilities import resolve
        from agent.prompts import capability_message
        from authentication.access_client import AccessSnapshot

        access = AccessSnapshot(
            username='TCL10095',
            permissions={'my-leave-requests': ['view', 'create']},
            companies=({'id': 4, 'name': 'Tanvir Constructions Ltd'},),
        )
        budget = BUDGETS[Tier.MINIMAL]
        capabilities = resolve(access, budget=budget)
        return capability_message(capabilities, list(offered), budget).content

    def test_it_says_no_tool_is_loaded_for_this_message(self):
        block = self._block()
        self.assertIn('THIS message', block)

    def test_it_forbids_claiming_the_assistant_cannot_reach_the_system(self):
        """The claim that made "what can you do?" answer wrongly.

        Omitting the idea is not enough -- the model reaches it on its own from
        "you have no tools" -- so the block has to rule it out in words. Every
        mention of the phrase must therefore be inside the prohibition.
        """
        block = self._block().lower()
        self.assertIn('do not say you are unable to access the system', block)

        before, _, _ = block.partition('do not say you are')
        self.assertNotIn('unable to access', before)
        self.assertNotIn('no access', before)

    def test_it_still_forbids_answering_data_questions_from_memory(self):
        block = self._block().lower()
        self.assertIn('never answer a question about their data from memory',
                      block)

    def test_it_still_lists_what_the_user_may_ask_for(self):
        """The list is the answer to "what can you do?", so it must be present
        on exactly the turn where no tool is."""
        self.assertIn('leave', self._block().lower())

    def test_a_user_who_holds_nothing_is_told_so_flatly(self):
        """The other no-tools case, which must not borrow the wording above.

        "You do have access on a message that asks for something specific" is
        true for somebody whose tools were merely not routed. For somebody who
        holds no permissions at all it is false, and it would have the
        assistant promising a lookup that can never happen.
        """
        from agent.budget import BUDGETS, Tier
        from agent.capabilities import resolve
        from agent.prompts import capability_message
        from authentication.access_client import AccessSnapshot

        budget = BUDGETS[Tier.MINIMAL]
        nothing = resolve(
            AccessSnapshot(username='TCL10095', permissions={}, companies=()),
            budget=budget,
        )
        block = capability_message(nothing, [], budget).content

        self.assertIn('NO tools', block)
        self.assertNotIn('you do, on a message that asks', block)


class ContinuityDoesNotStickTests(SimpleTestCase):
    """The follow-up bonus must not make a tool permanent.

    From conversation "Wrong idea of work". Having used `apply_for_leave`
    once, the bonus gave it a non-zero score on every later message -- and a
    non-zero score is a hit. So "can you draft me an email to setup a meeting
    with HR department?" was offered the leave tools, and "write in proper
    format" was answered with a fourth leave card. The assistant could not
    change the subject even when the user plainly had.

    The bonus still has to exist: "and last month?" carries none of the words
    that chose the tool the first time. What separates the two is not topic --
    neither matches a trigger -- but whether the message has a subject of its
    own at all.
    """

    def setUp(self):
        self.specs = all_specs()
        self.recent = ('apply_for_leave', 'leave_balance')

    def _names(self, message):
        return [
            spec.name for spec in
            router.select(self.specs, message, MINIMAL, recent_names=self.recent)
        ]

    def test_a_new_subject_drops_the_previous_tool(self):
        """The previous tools go. Whether the new subject matches a tool of
        its own is a separate question -- "attendance policy" reasonably
        reaches the attendance tool -- and what must not survive is the leave
        tool from two turns ago."""
        for message in ('Can you draft me an email to setup a meeting with HR '
                        'department?',
                        'Write in proper format.',
                        'summarise the attendance policy for me'):
            with self.subTest(message=message[:32]):
                offered = self._names(message)
                self.assertEqual(
                    [name for name in offered if name in self.recent], [],
                    f'{message[:32]!r} still carried {offered}',
                )

    def test_a_message_with_no_subject_of_its_own_gets_nothing(self):
        for message in ('Can you draft me an email to setup a meeting with HR '
                        'department?', 'Write in proper format.'):
            with self.subTest(message=message[:32]):
                self.assertEqual(self._names(message), [])

    def test_an_elliptical_follow_up_keeps_it(self):
        self.assertIn('apply_for_leave', self._names('and last month?'))

    def test_small_talk_drops_it_even_though_it_is_short(self):
        """Short enough to look elliptical, and still not a request. Without
        this the greeting bug comes back the moment a tool has been used."""
        for message in ('hello', 'thanks', 'ok', 'hi there'):
            with self.subTest(message=message):
                self.assertEqual(self._names(message), [])

    def test_a_real_request_still_routes_normally(self):
        self.assertEqual(self._names('what is my leave balance')[0],
                         'leave_balance')


class SmallTalkTests(SimpleTestCase):
    """What counts as a message that is not asking for anything."""

    def test_the_whole_message_must_be_conversational(self):
        self.assertTrue(router.is_small_talk('hello'))
        self.assertTrue(router.is_small_talk('good morning!'))
        self.assertTrue(router.is_small_talk('what can you do?'))

    def test_a_word_of_small_talk_inside_a_request_does_not_count(self):
        """"no" is conversational; "No, I want to apply for leave tomorrow"
        is not, and treating it as such would strand a correction."""
        self.assertFalse(router.is_small_talk(
            'No i want to apply for a casual leave for tomorrow'
        ))
        self.assertFalse(router.is_small_talk('hi, what is my leave balance?'))

    def test_a_long_message_is_never_small_talk(self):
        self.assertFalse(router.is_small_talk(' '.join(['ok'] * 20)))

    def test_an_empty_message_is_not_small_talk(self):
        """Nothing to answer is not the same as a greeting, and the caller
        should not get a different code path for it."""
        self.assertFalse(router.is_small_talk(''))
        self.assertFalse(router.is_small_talk(None))


class AnsweringTheAssistantsQuestionTests(SimpleTestCase):
    """The answer to a question the assistant just asked must reach a tool.

    Found live, in the panel. "create a project called Claude E2E Test Bridge,
    value about 25 crore" correctly offered `create_project`, and the model --
    also correctly -- asked what "25 crore" was in figures rather than
    guessing. The reply was `250000000`, which matches no trigger, no phrase
    and no tool name, so the next turn was offered **nothing** and the only
    thing the model could do was ask the same question again. The user was in a
    loop the assistant had started.

    `recent_names` could not save it: that is tools which *ran*, and a write
    tool's entire design is to ask before it runs. Offered and never called is
    the normal state of `create_project` at exactly the moment continuity is
    needed most.

    The bound is the same one continuity uses, because the risk is the same:
    only a message with no subject of its own is leaning on the previous turn.
    """

    def setUp(self):
        self.specs = all_specs()
        self.offered = ('create_project', 'find_project')

    def _names(self, message, offered_last=None):
        return [
            spec.name for spec in router.select(
                self.specs, message, MINIMAL,
                offered_last=self.offered if offered_last is None else offered_last,
            )
        ]

    def test_a_bare_figure_reaches_the_tool_that_asked_for_it(self):
        self.assertIn('create_project', self._names('250000000'))

    def test_so_does_a_bare_date_or_name(self):
        for answer in ('2026-10-01', 'Infrastructure', 'Purbachal Bridge'):
            with self.subTest(answer=answer):
                self.assertIn('create_project', self._names(answer))

    def test_a_message_with_its_own_subject_gets_nothing_from_this(self):
        """The rule that stops this becoming permanent. "show me the
        attendance report" has changed the subject, whatever was offered
        before it."""
        self.assertNotIn(
            'create_project',
            self._names('now show me the attendance report for last month'),
        )

    def test_nothing_offered_before_means_nothing_carried(self):
        """A bare figure on the first message of a conversation is still a
        message about nothing, and gets no tools."""
        self.assertEqual(self._names('250000000', offered_last=()), [])

    def test_small_talk_is_still_small_talk(self):
        """The short-circuit runs first and must stay first: "ok" after a
        question is not an instruction to act."""
        self.assertEqual(self._names('ok thanks'), [])
