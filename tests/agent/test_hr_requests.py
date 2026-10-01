"""What HR asks for that the assistant could not do, and what it told people.

* "Give me all the location names" -> "Head Office, AWT Tower Project, Ashulia
  Plant, and 16 other locations".
* "What is Rahim's leave balance?" -> the HR user's own balance, or nothing.
* "Apply leave for Rahim" -> needed an employee id nobody says out loud.
* "Cancel my leave" -> a "Cancel it" button HRM refuses for every request.
"""
from unittest import mock

from django.test import SimpleTestCase

from agent.budget import BUDGETS, Tier
from agent.interactions import Kind
from agent.tools.catalog import _people, leave_hr, leave_self, locations
from agent.tools.registry import ToolContext, get_tool
from agent.tools.results import Status
from authentication.access_client import AccessSnapshot

ADVANCED = BUDGETS[Tier.ADVANCED]

NINETEEN = tuple(
    {'id': n, 'name': name, 'company_id': 4}
    for n, name in enumerate(
        ['Head Office', 'AWT Tower Project', 'Ashulia Plant']
        + [f'Site {n:02d}' for n in range(1, 17)], start=1)
)


def a_context(locations_=NINETEEN, superuser=False, **kwargs):
    kwargs.setdefault('user', None)
    kwargs.setdefault('user_token', 'token')
    kwargs.setdefault('conversation_id', 'c')
    kwargs.setdefault('company_reference_id', 4)
    kwargs.setdefault('budget', ADVANCED)
    kwargs.setdefault('access', AccessSnapshot(
        username='hr', is_superuser=superuser,
        permissions={'leave-balance': ['view'],
                     'employee-leave-management': ['create', 'cancel'],
                     'my-leave-requests': ['view', 'create', 'cancel']},
        companies=({'id': 4, 'name': 'Tanvir Constructions Ltd'},),
        locations=locations_,
    ))
    return ToolContext(**kwargs)


class ListLocationsTests(SimpleTestCase):

    def test_every_location_is_named_not_three_and_a_count(self):
        result = locations.list_locations({}, a_context())
        self.assertEqual(result.status, Status.OK)
        self.assertIn('19 location(s)', result.text)
        for row in NINETEEN:
            self.assertIn(row['name'], result.text)
        self.assertNotIn('other locations', result.text)
        self.assertIn('complete', result.note)

    def test_only_this_companys_locations(self):
        mixed = NINETEEN + ({'id': 99, 'name': 'Other Co Yard', 'company_id': 9},)
        result = locations.list_locations({}, a_context(locations_=mixed))
        self.assertNotIn('Other Co Yard', result.text)

    def test_a_search_narrows_it(self):
        result = locations.list_locations({'search': 'ashulia'}, a_context())
        self.assertIn('1 location(s)', result.text)
        self.assertIn('Ashulia Plant', result.text)

    def test_someone_with_no_scope_list_is_read_from_hrm_across_pages(self):
        pages = {
            1: {'count': 150, 'results': [{'name': f'L{n}'} for n in range(100)]},
            2: {'count': 150, 'results': [{'name': f'L{n}'} for n in range(100, 150)]},
        }

        def responder(path, context, params=None):
            return pages[params['page']]

        with mock.patch.object(locations, 'get', side_effect=responder) as get:
            result = locations.list_locations(
                {}, a_context(locations_=(), superuser=True))
        self.assertIn('150 location(s) in the company', result.text)
        self.assertEqual(get.call_count, 2)
        self.assertEqual(get.call_args_list[0].args[2]['company_id'], 4)

    def test_an_unreadable_list_is_unavailable_not_empty(self):
        with mock.patch.object(locations, 'get', return_value='nonsense'):
            result = locations.list_locations(
                {}, a_context(locations_=(), superuser=True))
        self.assertEqual(result.status, Status.UNAVAILABLE)

    def test_it_is_offered_by_the_loop_not_by_a_permission(self):
        self.assertTrue(get_tool('list_locations').meta)


def a_balance(employee_id, full_name, leave_type, available, used=0, entitled=10):
    return {
        'employee': {'employee_id': employee_id, 'employee_full_name': full_name,
                     'employee_department': 'Engineering'},
        'leave_policy': {'id': 1, 'leave_type': leave_type},
        'year': 2026, 'total_used_days': used, 'carry_forward_balance': 0,
        'leave_balance': entitled, 'available_balance': available,
    }


class EmployeeLeaveBalanceTests(SimpleTestCase):

    def _run(self, arguments, payload):
        with mock.patch.object(leave_hr, 'get', return_value=payload) as get:
            result = leave_hr.employee_leave_balance(arguments, a_context())
        return result, get

    def test_another_employees_balance_by_name(self):
        result, get = self._run({'employee': 'Rahim', 'year': 2026}, {'results': [
            a_balance('TCL10104', 'Rahim Uddin', 'Casual Leave', 7, used=3),
            a_balance('TCL10104', 'Rahim Uddin', 'Sick Leave', 5.5, used=0),
        ]})
        self.assertEqual(result.status, Status.OK)
        self.assertIn('Rahim Uddin (TCL10104)', result.text)
        self.assertIn('12.5 days remaining in total', result.text)
        self.assertIn('Casual Leave: 7 left of 10 (3 used)', result.text)
        params = get.call_args.args[2]
        self.assertEqual(params['search'], 'Rahim')
        self.assertEqual(params['company_id'], 4)
        self.assertNotIn('employee_id', params)

    def test_an_employee_id_filters_exactly(self):
        _result, get = self._run({'employee': 'TCL10104'}, {'results': []})
        params = get.call_args.args[2]
        self.assertEqual(params['employee_id'], 'TCL10104')
        self.assertNotIn('search', params)

    def test_two_people_of_that_name_is_a_question_not_a_guess(self):
        result, _get = self._run({'employee': 'Rahim'}, {'results': [
            a_balance('TCL10104', 'Rahim Uddin', 'Casual Leave', 7),
            a_balance('TCL20007', 'Abdur Rahim', 'Casual Leave', 2),
        ]})
        self.assertIn('2 employees match', result.text)
        self.assertIn('TCL10104', result.text)
        self.assertIn('TCL20007', result.text)
        self.assertNotIn('days remaining', result.text)

    def test_a_match_on_leave_type_alone_is_not_this_person(self):
        """HRM's search also matches the leave type, so "annual" returns
        everybody with annual leave."""
        result, _get = self._run({'employee': 'Karim'}, {'results': [
            a_balance('TCL10104', 'Rahim Uddin', 'Karim Special Leave', 7),
        ]})
        self.assertEqual(result.status, Status.EMPTY)

    def test_nobody_named_is_invalid(self):
        result, _get = self._run({}, {'results': []})
        self.assertEqual(result.status, Status.INVALID)

    def test_it_needs_hrms_own_balance_permission(self):
        self.assertEqual(get_tool('employee_leave_balance').requires,
                         (('leave-balance', 'view'),))


class ApplyOnBehalfByNameTests(SimpleTestCase):

    POLICIES = {'leave': [{'id': 7, 'leave_type': 'Casual Leave'}]}

    def _run(self, arguments, employees):
        def responder(path, context, params=None):
            if path == _people.EMPLOYEES:
                return {'count': len(employees), 'results': employees}
            if path.endswith('/eligible-leave-policies/'):
                return self.POLICIES
            return {'can_submit': True, 'leave_days': 1}

        with mock.patch.object(_people, 'get', side_effect=responder), \
                mock.patch.object(leave_hr, 'get', side_effect=responder) as get:
            result = leave_hr.apply_leave_for_employee_preview(arguments, a_context())
        return result, get

    def test_a_name_is_resolved_to_the_employee(self):
        result, get = self._run(
            {'employee': 'Rahim', 'start_date': '2026-10-05',
             'leave_type': 'casual'},
            [{'employee_id': 'TCL10104', 'employee_full_name': 'Rahim Uddin'}],
        )
        self.assertEqual(result.status, Status.PROPOSED)
        self.assertEqual(result.interaction.kind, Kind.CONFIRM)
        self.assertEqual(result.interaction.arguments['employee_id_ref'], 'TCL10104')
        policy_call = [c for c in get.call_args_list
                       if c.args[0].endswith('/eligible-leave-policies/')][0]
        self.assertEqual(policy_call.args[2], {'employee_id': 'TCL10104'})

    def test_several_matches_ask_which_one(self):
        result, _get = self._run(
            {'employee': 'Rahim', 'start_date': '2026-10-05'},
            [{'employee_id': 'TCL10104', 'employee_full_name': 'Rahim Uddin'},
             {'employee_id': 'TCL20007', 'employee_full_name': 'Abdur Rahim'}],
        )
        self.assertEqual(result.status, Status.PROPOSED)
        self.assertEqual(result.interaction.kind, Kind.CHOICE)
        self.assertEqual(result.interaction.option_argument, 'employee_id_ref')
        self.assertEqual([o.id for o in result.interaction.options][:2],
                         ['TCL10104', 'TCL20007'])
        self.assertEqual(result.interaction.arguments['start_date'], '2026-10-05')

    def test_nobody_by_that_name_is_said_plainly(self):
        result, _get = self._run(
            {'employee': 'Nobody Here', 'start_date': '2026-10-05'}, [])
        self.assertEqual(result.status, Status.INVALID)
        self.assertIn('Nobody Here', result.text)

    def test_the_model_passes_a_name_not_an_invented_id(self):
        spec = get_tool('apply_leave_for_employee')
        self.assertIn('employee', spec.parameters['properties'])
        self.assertNotIn('employee_id_ref', spec.parameters['properties'])
        self.assertEqual(spec.parameters['required'], ['employee', 'start_date'])


class SelfCancelTests(SimpleTestCase):
    """HRM no longer lets an employee cancel submitted leave."""

    def test_a_request_hrm_will_not_cancel_gets_no_cancel_button(self):
        with mock.patch.object(leave_self, 'get', return_value={
            'id': 12, 'status': 'Pending', 'can_cancel': False,
            'leave_start_date': '2026-10-05', 'leave_end_date': '2026-10-05',
        }):
            result = leave_self.cancel_my_leave_preview(
                {'leave_request_id': 12}, a_context())
        self.assertEqual(result.status, Status.OK)
        self.assertIsNone(result.interaction)
        self.assertIn('cannot be cancelled by the employee', result.text)
        self.assertIn('HR or the approver', result.text)
        self.assertNotIn('400', result.text)

    def test_the_picker_is_not_shown_when_nothing_can_be_cancelled(self):
        with mock.patch.object(leave_self, 'get', return_value={'requests': [
            {'id': 12, 'status': 'Pending', 'can_cancel': False},
        ]}):
            result = leave_self.cancel_my_leave_preview({}, a_context())
        self.assertEqual(result.status, Status.OK)
        self.assertIsNone(result.interaction)
        self.assertIn('cannot be cancelled by the employee', result.text)

    def test_the_card_returns_if_hrm_allows_it_again(self):
        with mock.patch.object(leave_self, 'get', return_value={
            'id': 12, 'status': 'Pending', 'can_cancel': True,
            'leave_start_date': '2026-10-05', 'leave_end_date': '2026-10-05',
        }):
            result = leave_self.cancel_my_leave_preview(
                {'leave_request_id': 12}, a_context())
        self.assertEqual(result.status, Status.PROPOSED)
        self.assertEqual(result.interaction.options[0].id, 'cancel_request')
