"""The leave handlers, against the shapes HRM really returns.

Two kinds of thing are tested here, and the second is the reason the file is
long.

**That a handler reads HRM correctly.** Its endpoints wrap lists in several
different envelopes, spell a related object's name three different ways, and
paginate some responses and not others. Every one of those is a chance to
produce an empty list and report it as "you have no leave" -- a confident,
specific, wrong answer that looks nothing like a bug.

**That a handler sends HRM the right id.** HRM's leave viewset takes a
*LeaveRequestApproval* id on ``{pk}/approve/``, a *LeaveRequest* id on
``bulk-action/``, and a *LeaveRequest* id again on ``{pk}/detail/``. They are
small integers from overlapping ranges, so passing the wrong one does not raise
-- it finds a real row belonging to somebody else. There is no assertion HRM
can make on our behalf here, and no error we would see. Only these tests.
"""
from unittest import mock

from django.test import SimpleTestCase

from agent.budget import BUDGETS, Tier
from agent.interactions import Kind
from agent.tools.catalog import leave_approval, leave_hr, leave_self
from agent.tools.registry import ToolContext
from agent.tools.results import Status
from authentication.access_client import AccessSnapshot

MINIMAL = BUDGETS[Tier.MINIMAL]


def a_context(**kwargs):
    kwargs.setdefault('user', None)
    kwargs.setdefault('user_token', 'token')
    kwargs.setdefault('conversation_id', 'c')
    kwargs.setdefault('company_reference_id', 4)
    kwargs.setdefault('budget', MINIMAL)
    kwargs.setdefault('access', AccessSnapshot(
        username='asha',
        permissions={'my-leave-requests': ['view', 'create', 'cancel']},
        companies=({'id': 4, 'name': 'Tanvir Constructions Ltd'},),
    ))
    return ToolContext(**kwargs)


def name_of(row):
    """The employee name on a merged queue row."""
    return row.get('employee_name')


class LeaveBalanceTests(SimpleTestCase):

    def _run(self, payload):
        with mock.patch.object(leave_self, 'get', return_value=payload):
            return leave_self.leave_balance({'year': 2026}, a_context())

    def test_the_total_is_added_up_in_python(self):
        """Not by the model. A model asked to add a column is sometimes wrong,
        and "sometimes" is not a property anyone wants in a leave balance."""
        result = self._run({'data': [
            {'policy_name': 'Casual Leave', 'usable_leave_days': 7},
            {'policy_name': 'Sick Leave', 'usable_leave_days': 5.5},
        ]})
        self.assertEqual(result.status, Status.OK)
        self.assertIn('12.5 days remaining in total', result.text)

    def test_days_reserved_by_a_pending_request_are_called_out(self):
        """HRM treats a pending request as a hard reservation. Somebody reading
        "9 left" with 3 awaiting approval is reading a number they cannot all
        spend."""
        result = self._run({'data': [{
            'policy_name': 'Casual Leave',
            'usable_leave_days': 9,
            'pending_leave_days': 3,
        }]})
        self.assertIn('3 awaiting approval', result.text)

    def test_no_balance_rows_is_empty_not_zero(self):
        """"No balance has been opened for you" and "you have zero days" are
        different facts, and the second one sends somebody to argue with HR."""
        result = self._run({'data': []})
        self.assertEqual(result.status, Status.EMPTY)
        self.assertIn('not that they have zero days', result.text)

    def test_an_unreadable_shape_is_a_failure_not_an_emptiness(self):
        result = self._run({'unexpected': 'shape'})
        self.assertEqual(result.status, Status.UNAVAILABLE)

    def test_a_paginated_response_is_unwrapped(self):
        """HRM's v2 endpoints paginate; the rows sit under data.results."""
        result = self._run({'data': {'count': 1, 'results': [
            {'policy_name': 'Casual Leave', 'usable_leave_days': 4},
        ]}})
        self.assertEqual(result.status, Status.OK)
        self.assertIn('Casual', result.text)

    def test_the_answer_carries_a_link_the_model_did_not_write(self):
        result = self._run({'data': [
            {'policy_name': 'Casual Leave', 'usable_leave_days': 1},
        ]})
        hrefs = [ref['href'] for ref in result.references]
        self.assertIn('/leave-management/my-leave-requests?tab=balance', hrefs)


class ApplyForLeaveTests(SimpleTestCase):

    POLICIES = {'data': [
        {'id': 7, 'leave_type': 'Casual Leave'},
        {'id': 9, 'leave_type': 'Sick Leave'},
    ]}
    PREVIEW = {'data': {
        'leave_days': 3,
        'can_submit': True,
        'spans_multiple_years': False,
        'years': [{'year': 2026, 'usable_leave_days': 12, 'days_in_year': 3,
                   'fits': True}],
    }}

    def _preview(self, arguments, responses=None):
        responses = responses or [self.POLICIES, self.PREVIEW]
        with mock.patch.object(leave_self, 'get', side_effect=list(responses)):
            return leave_self.apply_for_leave_preview(arguments, a_context())

    def test_a_named_leave_type_goes_straight_to_the_confirmation(self):
        result = self._preview({
            'start_date': '2026-10-05', 'end_date': '2026-10-07',
            'leave_type': 'casual',
        })
        self.assertEqual(result.status, Status.PROPOSED)
        self.assertEqual(result.interaction.kind, Kind.CONFIRM)
        self.assertIn('Casual Leave', result.interaction.summary)

    def test_the_card_carries_hrms_day_count_not_ours(self):
        """The number on the card is HRM's, computed with the company's
        holidays and non-working days applied. Counting calendar days here
        would be wrong every time a weekend fell inside the range."""
        result = self._preview({
            'start_date': '2026-10-05', 'end_date': '2026-10-07',
            'leave_type': 'casual',
        })
        facts = {f.label: f.value for f in result.interaction.facts}
        self.assertEqual(facts['Working days used'], '3')

    def test_no_leave_type_asks_which_rather_than_guessing(self):
        with mock.patch.object(leave_self, 'get', return_value=self.POLICIES):
            result = leave_self.apply_for_leave_preview(
                {'start_date': '2026-10-05'}, a_context(),
            )
        self.assertEqual(result.interaction.kind, Kind.CHOICE)
        self.assertEqual(result.interaction.option_argument, 'leave_policy_id')
        # Answering asks the next question, it does not apply for anything.
        self.assertEqual(result.interaction.stage, 'preview')

    def test_an_ambiguous_leave_type_asks_rather_than_picking_the_first(self):
        """"Leave" matches both. Picking one is how somebody's unpaid leave
        gets booked as annual."""
        result = self._preview(
            {'start_date': '2026-10-05', 'leave_type': 'Leave'},
            responses=[self.POLICIES],
        )
        self.assertEqual(result.interaction.kind, Kind.CHOICE)

    def test_a_single_day_needs_no_end_date(self):
        result = self._preview({
            'start_date': '2026-10-05', 'leave_type': 'sick',
        })
        self.assertEqual(result.status, Status.PROPOSED)
        self.assertEqual(result.interaction.arguments['end_date'], '2026-10-05')

    def test_a_backwards_range_is_refused_before_hrm_sees_it(self):
        result = self._preview({
            'start_date': '2026-10-07', 'end_date': '2026-10-05',
            'leave_type': 'casual',
        }, responses=[])
        self.assertEqual(result.status, Status.INVALID)

    def test_a_relative_date_is_resolved_here(self):
        """A small model writes "tomorrow" into a date field. A lookup table is
        free and correct; a prompt asking a 3B model to convert it is neither."""
        result = self._preview({'start_date': 'tomorrow', 'leave_type': 'sick'})
        self.assertEqual(result.status, Status.PROPOSED)

    def test_a_date_it_cannot_resolve_asks_rather_than_guessing(self):
        result = self._preview({'start_date': 'next tuesday'}, responses=[])
        self.assertEqual(result.status, Status.INVALID)
        self.assertIn('exact date', result.text)

    def test_a_request_hrm_would_reject_is_never_offered_as_a_button(self):
        """Showing Submit on something that will 400 leads the user to click,
        wait, and get the refusal anyway."""
        blocked = {'data': {
            'can_submit': False,
            'blocking_reason': 'This overlaps an existing leave request.',
            'overlapping_request_id': 41,
        }}
        result = self._preview(
            {'start_date': '2026-10-05', 'leave_type': 'casual'},
            responses=[self.POLICIES, blocked],
        )
        self.assertEqual(result.status, Status.OK)
        self.assertIsNone(result.interaction)
        self.assertIn('overlaps', result.text)

    def test_a_year_that_does_not_fit_becomes_a_warning(self):
        spanning = {'data': {
            'leave_days': 6, 'can_submit': True, 'spans_multiple_years': True,
            'years': [
                {'year': 2026, 'usable_leave_days': 2, 'days_in_year': 4,
                 'fits': False, 'shortfall': 2},
                {'year': 2027, 'usable_leave_days': 10, 'days_in_year': 2,
                 'fits': True},
            ],
        }}
        result = self._preview(
            {'start_date': '2026-12-30', 'end_date': '2027-01-04',
             'leave_type': 'casual'},
            responses=[self.POLICIES, spanning],
        )
        warnings = ' '.join(result.interaction.warnings)
        self.assertIn('Not enough balance in 2026', warnings)
        self.assertIn('crosses a calendar year', warnings)


class ApprovalIdTests(SimpleTestCase):
    """The two id spaces. See the module docstring."""

    #: As ``LeaveRequestApprovalSerializer`` actually returns it: the row is a
    #: ``LeaveRequestApproval`` with ``fields = '__all__'``, and everything a
    #: person would recognise hangs off ``leave_request_details``. Written this
    #: way because the invented flat version of it passed every test in this
    #: file while the tool rendered "An employee · leave" in production.
    QUEUE = {'data': [{
        'id': 501,                      # LeaveRequestApproval
        'leave_request': 88,            # LeaveRequest, as a plain FK id
        'status': 'Pending',
        'can_override': False,
        'approver_type': 'Line Manager',
        'leave_request_details': {
            'id': 88,                   # LeaveRequest again -- must NOT win
            'employee_id': 'TCL10104',
            'employee_name': 'Rahim Uddin',
            'leave_type': 'Casual Leave',
            'start_date': '2026-10-05',
            'end_date': '2026-10-07',
            'days': 3,
            'status': 'Pending',
            'reason': 'Family matter',
        },
    }]}

    def test_approving_one_sends_the_approval_id(self):
        with mock.patch.object(leave_approval, 'get', return_value=self.QUEUE):
            card = leave_approval.approve_leave_preview(
                {'employee': 'Rahim'}, a_context(),
            )
        self.assertEqual(card.interaction.arguments['approval_id'], 501)

        with mock.patch.object(leave_approval, 'post', return_value={}) as sent:
            leave_approval.approve_leave(
                card.interaction.arguments, a_context(),
            )
        path = sent.call_args[0][0]
        self.assertIn('/501/approve/', path)
        self.assertNotIn('/88/', path)

    def test_bulk_sends_leave_request_ids(self):
        with mock.patch.object(leave_approval, 'get', return_value=self.QUEUE):
            card = leave_approval.bulk_leave_decision_preview(
                {'action': 'approve'}, a_context(),
            )
        # The options a user ticks are LeaveRequest ids, because that is what
        # bulk-action takes -- the opposite of the single-approve route.
        self.assertEqual(
            [o.id for o in card.interaction.options if o.id.isdigit()], ['88'],
        )

        with mock.patch.object(leave_approval, 'post', return_value={}) as sent:
            leave_approval.bulk_leave_decision(
                {'action': 'approve', 'selected': ['88']}, a_context(),
            )
        self.assertEqual(sent.call_args[0][2]['leave_request_ids'], [88])

    def test_the_deep_link_uses_the_request_id(self):
        """The screen is addressed by request, not by approval row."""
        with mock.patch.object(leave_approval, 'get', return_value=self.QUEUE):
            result = leave_approval.pending_leave_approvals({}, a_context())
        hrefs = [ref['href'] for ref in result.references]
        self.assertIn('/leave-management/employee-leave-management/88', hrefs)


class OneRowPerRequestTests(SimpleTestCase):
    """One request must reach the user once, however many rows HRM holds.

    From a real queue: leave request 2852 had **two** pending approval rows
    naming the same approver -- one because they are the employee's line
    manager, one because they are the department head -- since the policy sets
    both `is_line_manager_first_signatory` and `is_department_lead_first_signatory`
    and in a small company that is often one person. The approvals endpoint
    returns both, correctly, and the assistant turned them into a card asking
    which of two identical lines the user meant.

    The pick is not arbitrary. HRM's department-head branch calls
    ``_can_user_act_now()`` and 400s while the line-manager row below it is
    still pending, so the *later* stage is a dead button. Approving the
    earliest one cascades through the rest in HRM's own transaction.
    """

    #: Two rows, one request, in the order HRM happens to return them -- the
    #: department-head row first, so a fix that merely kept the first row would
    #: pass the count assertion and still send the id that 400s.
    QUEUE = {'data': [
        {
            'id': 602,                  # department head -- second stage
            'leave_request': 2852,
            'status': 'Pending',
            'department_lead': 'TCL10095',
            'signatory_layer_number': 'Department Head',
            'approver_type': 'Department Head',
            'leave_request_details': {
                'id': 2852,
                'employee_id': 'TCL10105',
                'employee_name': 'Md. Sakib Sami',
                'leave_type': 'Casual Leave',
                'start_date': '2026-09-18',
                'end_date': '2026-09-20',
                'days': 3,
                'status': 'Pending',
            },
        },
        {
            'id': 601,                  # line manager -- first stage
            'leave_request': 2852,
            'status': 'Pending',
            'line_manager': 'TCL10095',
            'approver_type': 'Line Manager',
            'leave_request_details': {
                'id': 2852,
                'employee_id': 'TCL10105',
                'employee_name': 'Md. Sakib Sami',
                'leave_type': 'Casual Leave',
                'start_date': '2026-09-18',
                'end_date': '2026-09-20',
                'days': 3,
                'status': 'Pending',
            },
        },
    ]}

    def _queue(self, payload=None):
        with mock.patch.object(leave_approval, 'get',
                               return_value=payload or self.QUEUE):
            return leave_approval._queue(a_context())

    def test_two_rows_on_one_request_collapse_to_one(self):
        self.assertEqual(len(self._queue()), 1)

    def test_the_row_kept_is_the_one_hrm_will_accept(self):
        """The line-manager row, not the department-head row above it."""
        self.assertEqual(self._queue()[0]['id'], 601)

    def test_naming_the_person_no_longer_lands_on_a_choice_card(self):
        """The reported symptom, exactly.

        "Approve Md. Sakib Sami's casual leave" matched *both* rows, so the
        one-match shortcut in `_pick_one` missed and the user was asked to
        choose between two lines rendering the same words. One row per request
        means the match is unique again and they get the confirmation card they
        asked for.
        """
        with mock.patch.object(leave_approval, 'get', return_value=self.QUEUE):
            result = leave_approval.approve_leave_preview(
                {'employee': 'Sakib'}, a_context(),
            )

        card = result.interaction
        self.assertEqual(card.kind, Kind.CONFIRM)
        self.assertIn('Md. Sakib Sami', card.title)
        self.assertEqual(card.arguments['approval_id'], 601)

    def test_an_unnamed_request_is_offered_once_not_twice(self):
        """With no name to go on the queue is still offered to pick from --
        that is deliberate, approving the wrong person's leave is not
        recoverable -- but it is offered as one option, not two."""
        with mock.patch.object(leave_approval, 'get', return_value=self.QUEUE):
            result = leave_approval.approve_leave_preview({}, a_context())

        card = result.interaction
        self.assertEqual(card.kind, Kind.CHOICE)
        self.assertEqual(
            [o.id for o in card.options if o.id != 'decline'], ['601'],
        )

    def test_the_list_counts_requests_not_approval_rows(self):
        with mock.patch.object(leave_approval, 'get', return_value=self.QUEUE):
            result = leave_approval.pending_leave_approvals({}, a_context())
        self.assertIn('1 leave request(s)', result.text)
        self.assertEqual(result.text.count('Md. Sakib Sami'), 1)

    def test_bulk_never_offers_the_same_request_id_twice(self):
        """Two ticks carrying one id is worse than a cosmetic duplicate: the
        options are keyed by LeaveRequest id, so the list sent to
        ``bulk-action/`` would name the same request twice."""
        with mock.patch.object(leave_approval, 'get', return_value=self.QUEUE):
            result = leave_approval.bulk_leave_decision_preview(
                {'action': 'approve'}, a_context(),
            )
        ids = [o.id for o in result.interaction.options if o.id.isdigit()]
        self.assertEqual(ids, ['2852'])

    def test_different_requests_are_not_collapsed(self):
        """The guard against fixing the duplicate by deleting the queue."""
        payload = {'data': self.QUEUE['data'] + ApprovalIdTests.QUEUE['data']}
        self.assertEqual(
            sorted(row['id'] for row in self._queue(payload)), [501, 601],
        )

    def test_a_row_with_no_readable_request_id_still_survives(self):
        """Unreadable ids must not all collapse onto one key and take each
        other out -- that would turn a display bug into a missing approval."""
        payload = {'data': [
            {'id': 701, 'status': 'Pending', 'leave_request_details': {}},
            {'id': 702, 'status': 'Pending', 'leave_request_details': {}},
        ]}
        self.assertEqual([row['id'] for row in self._queue(payload)], [701, 702])


class TheNamedPersonTests(SimpleTestCase):
    """Asking about one person must not answer about another.

    From a real session: "I want to approve tanvir ahmed's leave request"
    produced a card offering three other people's leave. Tanvir Ahmed had
    nothing waiting; `_pick_one` matched nobody and fell back to the whole
    queue with ``matches or found``. The assistant looked like it had found
    what was asked for, and the only thing between that and approving a
    stranger's leave was the user reading names on a card they had every
    reason to trust.
    """

    def _row(self, approval_id, request_id, person, **extra):
        row = {
            'id': approval_id,
            'leave_request': request_id,
            'status': 'Pending',
            'line_manager': 'TCL10095',
            'approver_type': 'Line Manager',
            'leave_request_details': {
                'id': request_id,
                'employee_id': f'TCL{request_id}',
                'employee_name': person,
                'leave_type': 'Casual Leave',
                'start_date': '2026-09-18',
                'end_date': '2026-09-20',
                'days': 3,
                'status': 'Pending',
            },
        }
        row.update(extra)
        return row

    def setUp(self):
        self.queue = {'data': [
            self._row(174, 79, 'Safuan Alam Saifee'),
            self._row(177, 80, 'Safuan Alam Saifee'),
            self._row(12485, 2733, 'Md. A Mahit Laskar'),
        ]}

    def _preview(self, arguments):
        with mock.patch.object(leave_approval, 'get', return_value=self.queue):
            return leave_approval.approve_leave_preview(arguments, a_context())

    # -- a date picks the request, and is never traded for another -----------

    def _dated(self, approval_id, request_id, start, end):
        row = self._row(approval_id, request_id, 'Ahsanul Amin Shanto')
        row['leave_request_details'].update(start_date=start, end_date=end)
        return row

    def _reject(self, arguments, rows):
        with mock.patch.object(leave_approval, 'get', return_value={'data': rows}):
            return leave_approval.reject_leave_preview(arguments, a_context())

    def test_the_request_on_the_date_they_named_is_the_one_on_the_card(self):
        rows = [self._dated(1, 11, '2026-09-24', '2026-09-27'),
                self._dated(2, 12, '2026-10-08', '2026-10-08')]
        result = self._reject({'employee': 'shanto', 'date': '2026-10-08'}, rows)
        self.assertEqual(result.interaction.arguments['approval_id'], 2)
        self.assertIn('8 October 2026', dict(
            (f.label, f.value) for f in result.interaction.facts)['Dates'])

    def test_a_date_with_no_request_gets_no_card_for_another_date(self):
        """Asked about 8 October, it opened a card for 24-27 September."""
        rows = [self._dated(1, 11, '2026-09-24', '2026-09-27')]
        result = self._reject({'employee': 'shanto', 'date': '2026-10-08'}, rows)
        self.assertEqual(result.status, Status.EMPTY)
        self.assertIsNone(result.interaction)
        self.assertIn('8 October 2026', result.text)
        self.assertIn('Do NOT open a card for a different date', result.note)

    def test_a_reason_already_given_is_on_the_card(self):
        rows = [self._dated(2, 12, '2026-10-08', '2026-10-08')]
        result = self._reject(
            {'employee': 'shanto', 'date': '2026-10-08', 'reason': 'Site audit that week'}, rows)
        self.assertEqual(result.interaction.fields[0].value, 'Site audit that week')

    def test_a_name_that_matches_nothing_offers_no_card_at_all(self):
        result = self._preview({'employee': 'tanvir ahmed'})
        self.assertEqual(result.status, Status.EMPTY)
        self.assertIsNone(result.interaction)

    def test_it_says_that_person_has_nothing_waiting(self):
        result = self._preview({'employee': 'tanvir ahmed'})
        self.assertIn('tanvir ahmed', result.text.lower())
        self.assertIn('Nothing from', result.text)

    def test_the_others_are_never_offered_as_theirs(self):
        """They are named to the model as context, and the model is told in
        the same breath not to pass them off as the person asked for -- in
        `note`, so the user is not shown the assistant being instructed."""
        result = self._preview({'employee': 'tanvir ahmed'})
        self.assertIn('Do NOT offer', result.note)
        self.assertNotIn('Do NOT', result.for_user)

    def test_a_two_word_name_still_matches_its_person(self):
        """The refusal must not be bought by breaking matching. Every token
        has to appear, so "safuan saifee" finds "Safuan Alam Saifee" even
        though it is not a substring of it."""
        result = self._preview({'employee': 'safuan saifee'})
        self.assertEqual(result.status, Status.PROPOSED)
        self.assertEqual(result.interaction.kind, Kind.CHOICE)
        self.assertEqual(
            sorted(o.id for o in result.interaction.options if o.id != 'decline'),
            ['174', '177'],
        )

    def test_one_match_goes_straight_to_the_confirmation(self):
        result = self._preview({'employee': 'mahit'})
        self.assertEqual(result.interaction.kind, Kind.CONFIRM)
        self.assertIn('Md. A Mahit Laskar', result.interaction.title)

    def test_an_employee_id_still_matches(self):
        result = self._preview({'employee': 'TCL2733'})
        self.assertEqual(result.interaction.kind, Kind.CONFIRM)


class MisspeltNamesTests(SimpleTestCase):
    """People type names they have heard, not names they have read.

    "Mahit Lasker" for "Md. A Mahit Laskar" -- one letter out on a surname
    nobody spells right first time. The strict matcher answered "nobody by
    that name is waiting", which is a true sentence about the wrong question
    and reads as the assistant being broken.

    What must not be traded away for it: a near-miss can never beat a real
    match, and a short name is never fuzzy-matched at all.
    """

    def _row(self, approval_id, request_id, person):
        return {
            'id': approval_id,
            'leave_request': request_id,
            'status': 'Pending',
            'line_manager': 'TCL10095',
            'can_act_now': True,
            'leave_request_details': {
                'id': request_id,
                'employee_id': f'TCL{request_id}',
                'employee_name': person,
                'leave_type': 'Casual Leave',
                'start_date': '2026-09-18',
                'end_date': '2026-09-20',
                'days': 3,
            },
        }

    def setUp(self):
        self.rows = [
            self._row(1, 2733, 'Md. A Mahit Laskar'),
            self._row(2, 79, 'Safuan Alam Saifee'),
            self._row(3, 88, 'Tanvir Ahmed'),
        ]

    def _match(self, typed, rows=None):
        """Through `_queue`, because that is what flattens HRM's wrapper --
        matching against an unmerged row would test nothing real."""
        with mock.patch.object(leave_approval, 'get',
                               return_value={'data': rows or self.rows}):
            found = leave_approval._queue(a_context())
        return [
            name_of(row) for row in leave_approval._matching(found, typed.lower())
        ]

    def test_a_surname_one_letter_out_still_finds_its_person(self):
        self.assertEqual(self._match('Mahit Lasker'), ['Md. A Mahit Laskar'])

    def test_the_honorific_need_not_be_typed(self):
        self.assertEqual(self._match('mahit laskar'), ['Md. A Mahit Laskar'])

    def test_a_middle_name_may_be_skipped(self):
        self.assertEqual(self._match('safuan saifee'), ['Safuan Alam Saifee'])

    def test_an_exact_match_is_never_beaten_by_a_near_one(self):
        """The rule that keeps fuzziness safe. With a real "Ahmed" in the
        queue, asking for Ahmed must not also drag in anyone who merely looks
        like one."""
        self.assertEqual(self._match('Tanvir Ahmed'), ['Tanvir Ahmed'])

    def test_a_different_person_is_still_a_different_person(self):
        self.assertEqual(self._match('Rahim Uddin'), [])

    def test_short_names_are_matched_strictly(self):
        """"Ali" and "Abi" are two people. Below four characters a near-miss
        is not a typo, and confusing them would approve the wrong leave."""
        rows = [self._row(9, 90, 'Abi Rahman')]
        self.assertEqual(self._match('ali', rows), [])
        # And the same row is found when spelt right, so the assertion above
        # is about the threshold rather than about a broken fixture.
        self.assertEqual(self._match('abi', rows), ['Abi Rahman'])

    def test_an_employee_id_is_matched_exactly(self):
        self.assertEqual(self._match('TCL2733'), ['Md. A Mahit Laskar'])

    def test_a_misspelling_still_ends_at_a_card_that_names_the_person(self):
        """The safety net. Fuzzy matching chooses what to show, never what to
        do -- the user still reads the name before anything happens."""
        with mock.patch.object(leave_approval, 'get',
                               return_value={'data': self.rows}):
            result = leave_approval.approve_leave_preview(
                {'employee': 'Mahit Lasker'}, a_context(),
            )
        self.assertEqual(result.interaction.kind, Kind.CONFIRM)
        self.assertIn('Md. A Mahit Laskar', result.interaction.title)


class WhoseTurnItIsTests(SimpleTestCase):
    """Named on a request is not the same as able to decide it.

    HRM's queue answers "are you an approver on this?". `approve_leave`
    enforces a different question -- `_can_user_act_now()` -- and refuses with
    a 400 when a department head tries to go before the line manager. The
    queue now reports `can_act_now` so the two agree, because a confirmation
    button that cannot work is the worst thing this panel can render: the user
    has already decided, and the failure arrives after the click.
    """

    def _row(self, approval_id, request_id, person, can_act, **extra):
        row = {
            'id': approval_id,
            'leave_request': request_id,
            'status': 'Pending',
            'department_lead': 'TCL10095',
            'can_act_now': can_act,
            'approver_type': 'Department Head',
            'leave_request_details': {
                'id': request_id,
                'employee_id': f'TCL{request_id}',
                'employee_name': person,
                'leave_type': 'Casual Leave',
                'start_date': '2026-09-18',
                'end_date': '2026-09-20',
                'days': 3,
            },
        }
        row.update(extra)
        return row

    def _with(self, rows_):
        return mock.patch.object(leave_approval, 'get',
                                 return_value={'data': rows_})

    def test_a_request_waiting_on_someone_else_gets_no_card(self):
        with self._with([self._row(601, 2852, 'Md. Sakib Sami', False)]):
            result = leave_approval.approve_leave_preview(
                {'employee': 'Sakib'}, a_context(),
            )
        self.assertEqual(result.status, Status.EMPTY)
        self.assertIsNone(result.interaction)
        self.assertIn('not', result.text.lower())
        self.assertIn('turn', result.text.lower())

    def test_the_queue_counts_only_what_the_user_can_decide(self):
        with self._with([self._row(601, 2852, 'Sakib', False),
                         self._row(602, 2853, 'Rahim', True)]):
            result = leave_approval.pending_leave_approvals({}, a_context())
        self.assertIn('1 leave request(s) waiting', result.text)
        self.assertIn('Rahim', result.text)
        # Still mentioned, because work coming your way is worth knowing about
        # -- but counted apart from the decisions on offer.
        self.assertIn('earlier approver', result.text)

    def test_a_queue_of_nothing_actionable_reads_as_nothing_to_do(self):
        with self._with([self._row(601, 2852, 'Sakib', False)]):
            result = leave_approval.pending_leave_approvals({}, a_context())
        self.assertEqual(result.status, Status.EMPTY)

    def test_bulk_does_not_offer_a_tick_box_that_would_fail(self):
        with self._with([self._row(601, 2852, 'Sakib', False),
                         self._row(602, 2853, 'Rahim', True)]):
            result = leave_approval.bulk_leave_decision_preview(
                {'action': 'approve'}, a_context(),
            )
        ids = [o.id for o in result.interaction.options if o.id.isdigit()]
        self.assertEqual(ids, ['2853'])
        self.assertIn('earlier approver', ' '.join(result.interaction.warnings))

    def test_the_actionable_row_wins_the_duplicate(self):
        """Both rows are the same request. The one that works is the one the
        user gets, regardless of which stage it sits at."""
        blocked = self._row(602, 2852, 'Sakib', False)
        works = self._row(601, 2852, 'Sakib', True)
        works.pop('department_lead')
        works['line_manager'] = 'TCL10095'
        with self._with([blocked, works]):
            self.assertEqual(
                [r['id'] for r in leave_approval._queue(a_context())], [601],
            )

    def test_an_hrm_without_the_field_behaves_as_before(self):
        """`can_act_now` is new. An older HRM omits it, and hiding a whole
        queue because one key is absent is worse than the bug it fixes."""
        row = self._row(601, 2852, 'Sakib', True)
        row.pop('can_act_now')
        with self._with([row]):
            result = leave_approval.pending_leave_approvals({}, a_context())
        self.assertEqual(result.status, Status.OK)


class RejectingTests(SimpleTestCase):

    QUEUE = ApprovalIdTests.QUEUE

    def test_rejecting_asks_for_a_reason_because_hrm_requires_one(self):
        with mock.patch.object(leave_approval, 'get', return_value=self.QUEUE):
            card = leave_approval.reject_leave_preview(
                {'employee': 'Rahim'}, a_context(),
            )
        self.assertEqual(card.interaction.kind, Kind.INPUT)
        required = [f.name for f in card.interaction.fields if f.required]
        self.assertEqual(required, ['comments'])

    def test_rejecting_without_a_reason_is_refused_here_not_by_hrm(self):
        with mock.patch.object(leave_approval, 'post') as sent:
            result = leave_approval.reject_leave(
                {'approval_id': 501, 'comments': '  '}, a_context(),
            )
        self.assertEqual(result.status, Status.INVALID)
        sent.assert_not_called()

    def test_a_bulk_rejection_needs_a_reason_too(self):
        with mock.patch.object(leave_approval, 'post') as sent:
            result = leave_approval.bulk_leave_decision(
                {'action': 'reject', 'selected': ['88']}, a_context(),
            )
        self.assertEqual(result.status, Status.INVALID)
        sent.assert_not_called()


class BulkOutcomeTests(SimpleTestCase):

    def test_a_partial_outcome_is_reported_as_one(self):
        """HRM applies these one at a time in their own savepoints, so some
        succeeding and some not is normal. "Approved" would be a lie to the two
        people whose leave was not."""
        response = {'data': {
            'action': 'approve', 'total': 3, 'succeeded': 1, 'failed': 2,
            'results': [
                {'leave_request_id': 1, 'employee_name': 'A', 'success': True,
                 'message': 'Done'},
                {'leave_request_id': 2, 'employee_name': 'B', 'success': False,
                 'message': 'It is not your turn to act on this request'},
                {'leave_request_id': 3, 'employee_name': 'C', 'success': False,
                 'message': 'Leave request already Approved.'},
            ],
        }}
        with mock.patch.object(leave_approval, 'post', return_value=response):
            result = leave_approval.bulk_leave_decision(
                {'action': 'approve', 'selected': ['1', '2', '3']}, a_context(),
            )
        self.assertIn('Approved 1 of 3', result.text)
        self.assertIn('2 could not be done', result.text)
        self.assertIn('not your turn', result.text)

    def test_nothing_ticked_writes_nothing(self):
        with mock.patch.object(leave_approval, 'post') as sent:
            result = leave_approval.bulk_leave_decision(
                {'action': 'approve', 'selected': []}, a_context(),
            )
        self.assertEqual(result.status, Status.INVALID)
        sent.assert_not_called()

    def test_the_checkbox_list_is_capped_by_the_tier(self):
        rows = {'data': [
            {'id': 500 + i, 'leave_request_id': i, 'employee_name': f'E{i}',
             'leave_start_date': '2026-10-05', 'leave_end_date': '2026-10-05'}
            for i in range(1, 30)
        ]}
        with mock.patch.object(leave_approval, 'get', return_value=rows):
            card = leave_approval.bulk_leave_decision_preview(
                {'action': 'approve'}, a_context(),
            )
        picks = [o for o in card.interaction.options if o.id.isdigit()]
        self.assertEqual(len(picks), MINIMAL.max_bulk_items)
        self.assertIn('on the approvals screen',
                      ' '.join(card.interaction.warnings))

    def test_nothing_is_preselected(self):
        """"Approve all my pending leave" is said loosely. A card that arrives
        pre-ticked turns a loose sentence into fourteen approvals on one click.
        """
        with mock.patch.object(leave_approval, 'get',
                               return_value=ApprovalIdTests.QUEUE):
            card = leave_approval.bulk_leave_decision_preview(
                {'action': 'approve'}, a_context(),
            )
        self.assertEqual(card.interaction.fields, ())


class WhoIsOnLeaveTests(SimpleTestCase):

    #: As ``dashboard/providers/workforce.py`` builds it: ``_leave_row``
    #: spells the person ``name`` and the dates ``from``/``to``, adds
    #: ``returns_on`` (the day *after* the leave ends), and ``by_department``
    #: is a ``{label: count}`` mapping rather than a list of rows.
    SUMMARY = {'data': {
        'as_of': '2026-10-05',
        'on_leave_today': 2,
        'starting_within_7_days': 3,
        'people': [
            {'record_id': 88, 'employee_id': 'TCL10104', 'name': 'Rahim Uddin',
             'department': 'Finance', 'designation': 'Officer',
             'leave_type': 'Casual Leave', 'status': 'Approved',
             'from': '2026-10-05', 'to': '2026-10-07', 'days': 3,
             'returns_on': '2026-10-08', 'reason': 'Family matter'},
            {'record_id': 89, 'employee_id': 'TCL10110', 'name': 'Asha Begum',
             'department': 'Finance', 'designation': 'Analyst',
             'leave_type': 'Sick Leave', 'status': 'Approved',
             'from': '2026-10-04', 'to': '2026-10-05', 'days': 2,
             'returns_on': '2026-10-06', 'reason': 'Unwell'},
        ],
        'by_department': {'Finance': 2},
    }}

    def test_a_date_is_passed_as_as_of(self):
        with mock.patch.object(leave_hr, 'get',
                               return_value=self.SUMMARY) as sent:
            leave_hr.who_is_on_leave({'date': '2026-10-05'}, a_context())
        self.assertEqual(sent.call_args[0][2]['as_of'], '2026-10-05')

    def test_tomorrow_is_resolved_to_a_date(self):
        with mock.patch.object(leave_hr, 'get',
                               return_value=self.SUMMARY) as sent:
            leave_hr.who_is_on_leave({'date': 'tomorrow'}, a_context())
        self.assertRegex(sent.call_args[0][2]['as_of'], r'^\d{4}-\d{2}-\d{2}$')

    def test_the_people_and_the_breakdown_are_both_reported(self):
        with mock.patch.object(leave_hr, 'get', return_value=self.SUMMARY):
            result = leave_hr.who_is_on_leave({}, a_context())
        self.assertIn('2 on approved leave', result.text)
        self.assertIn('Rahim Uddin', result.text)
        self.assertIn('Finance: 2', result.text)
        self.assertIn('3 more start within the next 7 days', result.text)

    def test_nobody_away_is_an_answer_not_a_failure(self):
        with mock.patch.object(leave_hr, 'get', return_value={'data': {
            'as_of': '2026-10-05', 'on_leave_today': 0, 'people': [],
        }}):
            result = leave_hr.who_is_on_leave({}, a_context())
        self.assertEqual(result.status, Status.EMPTY)
        self.assertIn('Nobody is on approved leave', result.text)

    def test_one_permitted_location_narrows_the_query(self):
        context = a_context(location_ids=(3,))
        with mock.patch.object(leave_hr, 'get',
                               return_value=self.SUMMARY) as sent:
            leave_hr.who_is_on_leave({}, context)
        self.assertEqual(sent.call_args[0][2]['location'], 3)

    def test_several_locations_leave_the_scoping_to_hrm(self):
        """HRM's ScopeFilter applies company and location and cannot be asked
        not to, so passing nothing means "everywhere I may see", not
        "everywhere"."""
        context = a_context(location_ids=(3, 4))
        with mock.patch.object(leave_hr, 'get',
                               return_value=self.SUMMARY) as sent:
            leave_hr.who_is_on_leave({}, context)
        self.assertNotIn('location', sent.call_args[0][2])


class ApplyingForSomebodyElseTests(SimpleTestCase):

    POLICIES = {'data': [{'id': 7, 'leave_type': 'Casual Leave'}]}
    PREVIEW = {'data': {'leave_days': 2, 'can_submit': True, 'years': []}}

    def test_the_card_warns_that_it_skips_two_approval_stages(self):
        """HRM sets created_by_hr, which suppresses the line-manager and
        department-head rows entirely. An HR user clicking a form has no other
        way to find that out."""
        with mock.patch.object(leave_hr, 'get',
                               side_effect=[self.POLICIES, self.PREVIEW]):
            card = leave_hr.apply_leave_for_employee_preview({
                'employee_id_ref': 'TCL10104',
                'start_date': '2026-10-05',
                'end_date': '2026-10-06',
                'leave_type': 'casual',
            }, a_context())
        self.assertIn('skips the line manager',
                      ' '.join(card.interaction.warnings))

    def test_the_employee_is_named_on_the_card(self):
        with mock.patch.object(leave_hr, 'get',
                               side_effect=[self.POLICIES, self.PREVIEW]):
            card = leave_hr.apply_leave_for_employee_preview({
                'employee_id_ref': 'TCL10104',
                'start_date': '2026-10-05',
                'leave_type': 'casual',
            }, a_context())
        self.assertIn('TCL10104', card.interaction.title)

    def test_no_employee_is_refused_rather_than_defaulted_to_the_caller(self):
        """Silently filing it for the caller instead would be the worst
        available outcome: a leave request in the wrong person's name."""
        result = leave_hr.apply_leave_for_employee_preview(
            {'start_date': '2026-10-05'}, a_context(),
        )
        self.assertEqual(result.status, Status.INVALID)


class ItSaysWhichLeaveTests(SimpleTestCase):
    """That the answer names the thing it is about.

    Every assertion here is one word appearing in a sentence, which looks like
    the least interesting kind of test in this file. It is here because its
    absence shipped.

    The handlers read HRM's fields by trying several spellings in turn and
    falling back to a generic word when none match -- ``'Leave'``, ``'An
    employee'``, ``'—'``. That is the right behaviour for a field that is
    genuinely missing, and it is indistinguishable from the behaviour when
    every spelling is *wrong*: no exception, no empty list, no log line. The
    balance tool answered "Leave: 5 days remaining" four times over, with four
    correct numbers, for as long as it took somebody to look at it and say that
    is not an answer.

    The fixtures above are now copied from HRM's serialisers, so what these add
    is the part the older tests left out: they asserted the *numbers* were
    right, and never that the row said what kind of leave it was.
    """

    def test_the_balance_names_each_kind_of_leave(self):
        payload = {'data': [
            {'policy_name': 'Casual Leave', 'usable_leave_days': 7,
             'annual_leave_entitlement': 10, 'total_used_days': 3},
            {'policy_name': 'Sick Leave', 'usable_leave_days': 5},
        ]}
        with mock.patch.object(leave_self, 'get', return_value=payload):
            result = leave_self.leave_balance({'year': 2026}, a_context())

        self.assertIn('Casual Leave', result.text)
        self.assertIn('Sick Leave', result.text)
        # The fallback must not appear as a label. Asserted explicitly because
        # the failure is not an absence -- it is a plausible word in its place.
        self.assertNotIn('- Leave:', result.text)

    def test_the_approval_queue_names_the_person_and_the_leave(self):
        with mock.patch.object(leave_approval, 'get',
                               return_value=ApprovalIdTests.QUEUE):
            result = leave_approval.pending_leave_approvals({}, a_context())

        self.assertIn('Rahim Uddin', result.text)
        self.assertIn('Casual Leave', result.text)
        self.assertIn('3 day(s)', result.text)
        self.assertNotIn('An employee', result.text)

    def test_an_approval_card_names_the_person_and_the_leave(self):
        """The card matters more than the line: it is what a write is
        confirmed against, and "Approve This employee's leave?" over a blank
        date range is a button nobody can answer responsibly."""
        # Named, because an unqualified "approve" deliberately shows the queue
        # to choose from rather than guessing whose leave is meant.
        with mock.patch.object(leave_approval, 'get',
                               return_value=ApprovalIdTests.QUEUE):
            result = leave_approval.approve_leave_preview(
                {'employee': 'Rahim'}, a_context(),
            )

        card = result.interaction
        facts = {fact.label: fact.value for fact in card.facts}
        self.assertIn('Rahim Uddin', card.title)
        self.assertEqual(facts['Leave type'], 'Casual Leave')
        self.assertEqual(facts['Days'], '3')
        self.assertNotIn('—', facts['Dates'])

    def test_who_is_on_leave_names_people_and_when_they_are_back(self):
        with mock.patch.object(leave_hr, 'get',
                               return_value=WhoIsOnLeaveTests.SUMMARY):
            result = leave_hr.who_is_on_leave({}, a_context())

        self.assertIn('Rahim Uddin', result.text)
        self.assertIn('Casual Leave', result.text)
        # `returns_on`, not the last day off: somebody reading "back 2026-10-07"
        # for leave that ends on the 7th expects them at their desk that day.
        self.assertIn('back 2026-10-08', result.text)
        self.assertIn('Finance: 2', result.text)

    def test_a_missing_field_still_falls_back_rather_than_raising(self):
        """The fallback is right when a field is genuinely absent. Keeping that
        working is why the fix was more spellings, not fewer."""
        with mock.patch.object(leave_self, 'get',
                               return_value={'data': [{'usable_leave_days': 2}]}):
            result = leave_self.leave_balance({'year': 2026}, a_context())
        self.assertEqual(result.status, Status.OK)
        self.assertIn('Leave:', result.text)


class PolicyListEnvelopeTests(SimpleTestCase):
    """The envelope HRM's eligible-policy endpoints actually use.

    Both of them build their response with
    ``MetadataBuilder.add_employee_eligible_leave_policies(key="leave", ...)``,
    which nests the list under ``{"leave": {"count", "next", "results"}}``.
    The handlers looked under ``leave_policies``/``leave_types``/``data`` and
    found nothing.

    What made that costly rather than merely wrong was the line that read
    ``rows(...) or []``. ``rows`` returns ``None`` for "I could not read this"
    and ``[]`` for "there is genuinely nothing", precisely so the two can be
    told apart -- and ``or []`` threw that away. So an unparsed response became
    "you have no leave types available to you", and the assistant told somebody
    with three of them to go and speak to their HR administrator.

    Both halves are pinned here: the key, and the refusal to turn an outage
    into an emptiness.
    """

    ENVELOPE = {'leave': {'count': 2, 'next': None, 'results': [
        {'id': 7, 'leave_type': 'Casual Leave', 'leave_days_per_year': 10},
        {'id': 8, 'leave_type': 'Medical Leave', 'leave_days_per_year': 14},
    ]}}

    def test_leave_types_reads_the_metadata_builder_envelope(self):
        with mock.patch.object(leave_self, 'get', return_value=self.ENVELOPE):
            result = leave_self.leave_types({}, a_context())

        self.assertEqual(result.status, Status.OK)
        self.assertIn('Casual Leave', result.text)
        self.assertIn('Medical Leave', result.text)

    def test_applying_finds_the_policies_rather_than_refusing(self):
        with mock.patch.object(leave_self, 'get', return_value=self.ENVELOPE):
            choices, problem = leave_self._policy_choices(a_context())

        self.assertIsNone(problem)
        self.assertEqual(
            choices,
            [{'id': '7', 'label': 'Casual Leave'},
             {'id': '8', 'label': 'Medical Leave'}],
        )

    def test_applying_for_somebody_else_reads_the_same_envelope(self):
        with mock.patch.object(leave_hr, 'get', return_value=self.ENVELOPE):
            choices, problem = leave_hr._eligible_policies(a_context(), 'TCL10104')

        self.assertIsNone(problem)
        self.assertEqual([c['label'] for c in choices],
                         ['Casual Leave', 'Medical Leave'])

    def test_an_unreadable_response_is_not_reported_as_having_none(self):
        """The distinction ``or []`` destroyed. Somebody told they have no
        leave types goes and argues with HR about a parsing bug."""
        with mock.patch.object(leave_self, 'get', return_value={'unexpected': 1}):
            _choices, problem = leave_self._policy_choices(a_context())

        self.assertIsNotNone(problem)
        self.assertIn('could not be read', problem)
        self.assertNotIn('no leave types', problem)

    def test_a_genuinely_empty_list_still_says_so(self):
        """The other half: when HRM really does offer nothing, that is a
        finding and must not be dressed up as an outage."""
        empty_envelope = {'leave': {'count': 0, 'next': None, 'results': []}}
        with mock.patch.object(leave_self, 'get', return_value=empty_envelope):
            _choices, problem = leave_self._policy_choices(a_context())

        self.assertIsNotNone(problem)
        self.assertIn('no leave types', problem)


class ApplyingEndToEndTests(SimpleTestCase):
    """The whole two-phase path for one leave application, in one test.

    Every piece of this was already covered on its own and the feature was
    still completely broken, which is the reason this class exists. The preview
    built a correct card; the handler sent a correct POST for the arguments it
    was given; the executor bound the card to its tool; ``execute_confirmed``
    ran the handler. What nothing tested was the *join* -- and the join was
    where the policy id was dropped, so every confirmed leave application in
    the product failed with "Requested object was not found" while the card
    above it said "Confirmed."

    So this asserts the one thing that matters to a person using it: click
    Submit on a card that says Casual Leave, and HRM receives a request for
    casual leave.
    """

    START = '2026-09-23'

    #: HRM's eligible-policy list, in its real envelope -- `MetadataBuilder`
    #: nests it under the key the caller asked for.
    POLICIES = {'leave': {'count': 2, 'next': None, 'results': [
        {'id': 1, 'leave_type': 'Casual Leave'},
        {'id': 4, 'leave_type': 'Sick Leave'},
    ]}}

    PREVIEW = {'leave_days': 1, 'can_submit': True, 'years': [
        {'year': 2026, 'usable_leave_days': 5, 'days_in_year': 1, 'fits': True},
    ]}

    def _card_for(self, arguments):
        """Phase one: the model calls the tool, and a card comes back."""
        from agent.capabilities import resolve
        from agent.tools.executor import execute
        from agent.tools.registry import get_tool

        def fake_get(path, context, params=None):
            return self.PREVIEW if 'preview' in path else self.POLICIES

        spec = get_tool('apply_for_leave')
        context = a_context()
        capabilities = resolve(context.access, [spec], budget=MINIMAL)

        with mock.patch.object(leave_self, 'get', side_effect=fake_get):
            result = execute(
                {'name': 'apply_for_leave', 'arguments': arguments},
                capabilities, context, MINIMAL,
            )
        return result

    def test_the_card_shows_the_leave_type_the_user_asked_for(self):
        result = self._card_for({'leave_type': 'casual', 'start_date': self.START})
        self.assertEqual(result.status, Status.PROPOSED)
        card = result.interaction
        self.assertEqual(card.kind, Kind.CONFIRM)
        facts = {fact.label: fact.value for fact in card.facts}
        self.assertEqual(facts['Leave type'], 'Casual Leave')

    def test_the_card_carries_the_resolved_policy_id_not_the_typed_name(self):
        """`leave_policy_id` is deliberately absent from the tool's schema --
        a model must never pick a policy id -- so it can only have come from
        the preview resolving the name against HRM's own list."""
        card = self._card_for(
            {'leave_type': 'casual', 'start_date': self.START}
        ).interaction
        self.assertEqual(card.arguments['leave_policy_id'], '1')

    def test_a_missing_end_date_becomes_the_start_date_on_the_card(self):
        """A one-day leave is the common case, and an empty string reaches HRM
        as a blank date rather than as a single day."""
        card = self._card_for(
            {'leave_type': 'casual', 'start_date': self.START, 'end_date': ''}
        ).interaction
        self.assertEqual(card.arguments['end_date'], self.START)

    def test_clicking_submit_sends_hrm_that_leave_type(self):
        """Phase two, and the assertion the whole class is for.

        The body asserted here is the body HRM was separately confirmed to
        accept; before the fix this POST carried ``leave_policy: None``.
        """
        from conversations.models import PendingInteraction

        card = self._card_for(
            {'leave_type': 'casual', 'start_date': self.START}
        ).interaction

        row = mock.Mock(
            spec=[
                'id', 'conversation_id', 'tool_name', 'arguments', 'stage',
                'option_argument', 'payload', 'kind', 'status', 'is_open',
            ],
            id='i-1', conversation_id='c-1',
            tool_name='apply_for_leave', arguments=dict(card.arguments),
            stage=card.stage, option_argument='', kind='confirm',
            payload={'kind': 'confirm', 'title': 'Submit this leave request?',
                     'options': [{'id': 'submit', 'label': 'Submit'}]},
            status=PendingInteraction.Status.PENDING, is_open=True,
        )

        sent = {}

        def fake_post(path, context, data=None):
            sent['path'] = path
            sent['data'] = data
            return {'data': {'id': 2249, 'status': 'Pending'}}

        from agent.tools import confirmed

        context = a_context()
        with mock.patch.object(confirmed, 'snapshot_for', return_value=context.access), \
                mock.patch.object(leave_self, 'post', side_effect=fake_post):
            outcome = confirmed.execute_confirmed(
                row, None, 'token', 'submit', {},
            )

        self.assertEqual(outcome.status, PendingInteraction.Status.ANSWERED)
        self.assertEqual(outcome.result.status, Status.OK)
        self.assertTrue(outcome.wrote)
        self.assertTrue(sent['path'].endswith('/create/'))
        self.assertEqual(sent['data']['leave_policy'], '1')
        self.assertEqual(sent['data']['leave_start_date'], self.START)
        self.assertEqual(sent['data']['leave_end_date'], self.START)
