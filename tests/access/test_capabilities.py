"""What a person may ask the assistant for, and what it may see on their behalf.

Two questions, and they fail in different directions, so they are tested apart:

* **May they use this ability at all?** Resolved from HRM's permission map
  before the model runs. A tool they do not hold is never described to the
  model, so it cannot be attempted, guessed at, or talked into existence.
* **How far does the data reach?** A person with access to two of a company's
  sites must get answers about those two sites — not about the company, and
  not about a third site they named.

The second is the one with teeth, because HRM does not enforce it uniformly.
``attendance-records/analytics`` returns the whole company when no
``location_id`` is passed; the frontend always passes one. So a tool that let
the model choose the location would be a supported way to read every site in
the company, and it would look like a feature working correctly. These tests
pin the rule that closes that: the executor fills the location in, from the
snapshot, every time.
"""
from unittest import mock

from django.test import SimpleTestCase

from agent.budget import BUDGETS, Tier
from agent.capabilities import resolve
from agent.interactions import Interaction, Kind, Option
from agent.tools.executor import execute
from agent.tools.registry import Confirm, Scope, ToolContext, ToolSpec
from agent.tools.results import Status, ok, proposed
from authentication.access_client import AccessSnapshot

MINIMAL = BUDGETS[Tier.MINIMAL]
STANDARD = BUDGETS[Tier.STANDARD]
ADVANCED = BUDGETS[Tier.ADVANCED]


def snapshot(permissions=None, locations=(), companies=(), is_superuser=False,
             degraded=False):
    return AccessSnapshot(
        username='asha',
        permissions=permissions or {},
        locations=locations,
        companies=companies or ({'id': 4, 'name': 'Tanvir Constructions Ltd'},),
        is_superuser=is_superuser,
        degraded=degraded,
    )


def spec(name='thing', requires=(('employee-leave', 'view'),), scope=Scope.SELF,
         mutating=False, handler=None, mode='all', confirm=Confirm.ALWAYS,
         preview=None, meta=False):
    if mutating and confirm == Confirm.ALWAYS and preview is None:
        preview = lambda arguments, context: proposed(
            'Ask them to confirm.', a_card(),
        )
    return ToolSpec(
        name=name,
        description=f'Do {name}',
        summary=f'Do {name}',
        parameters={'type': 'object', 'properties': {}, 'required': []},
        handler=handler or (lambda arguments, context: ok('done')),
        requires=requires,
        requires_mode=mode,
        scope=scope,
        mutating=mutating,
        confirm=confirm,
        preview=preview,
        meta=meta,
    )


def a_card(**kwargs):
    kwargs.setdefault('kind', Kind.CONFIRM)
    kwargs.setdefault('title', 'Do the thing?')
    kwargs.setdefault('options', (Option('go', 'Go ahead'),))
    return Interaction(**kwargs)


class PermissionResolutionTests(SimpleTestCase):

    def test_a_tool_the_user_holds_is_allowed(self):
        caps = resolve(snapshot({'employee-leave': ['view']}), [spec()])
        self.assertEqual(caps.names, ['thing'])

    def test_a_tool_the_user_lacks_is_not_offered(self):
        caps = resolve(snapshot({'record-attendance': ['view']}), [spec()])
        self.assertEqual(caps.names, [])
        self.assertEqual(len(caps.denied), 1)

    def test_the_wrong_action_on_the_right_feature_is_not_enough(self):
        """Holding employee-leave:create does not confer employee-leave:view.

        HRM grants per (feature, action) pair and so does this. Collapsing to
        "has any action on the feature" is the shortcut that turns a read grant
        into an approve grant somewhere down the catalogue.
        """
        caps = resolve(snapshot({'employee-leave': ['create']}), [spec()])
        self.assertEqual(caps.names, [])

    def test_a_superuser_holds_everything(self):
        caps = resolve(snapshot({}, is_superuser=True), [spec()])
        self.assertEqual(caps.names, ['thing'])

    def test_any_mode_matches_hrms_multi_feature_decorators(self):
        """@require_permission(['hr-leave-requests', 'leave-approval'], ['view'])."""
        tool = spec(
            requires=(('hr-leave-requests', 'view'), ('leave-approval', 'view')),
            mode='any',
        )
        caps = resolve(snapshot({'leave-approval': ['view']}), [tool])
        self.assertEqual(caps.names, ['thing'])

    def test_all_mode_requires_every_pair(self):
        tool = spec(requires=(('a', 'view'), ('b', 'view')))
        caps = resolve(snapshot({'a': ['view']}), [tool])
        self.assertEqual(caps.names, [])
        self.assertEqual(caps.denied[0][1], ('b:view',))

    def test_a_refusal_names_what_is_missing(self):
        caps = resolve(snapshot({}), [spec()])
        message = caps.refusal_for('thing')
        self.assertIn('employee-leave:view', message)
        self.assertIn('administrator', message)


class MetaToolTests(SimpleTestCase):
    """A meta tool (find_capability) is callable but never counted as a
    held ability -- see ToolSpec.meta. A tool with requires=() that skipped
    this exclusion made every caller, including one with no real HRM
    permissions, appear to hold an ability, which broke the assistant's
    "you hold nothing" messaging for exactly that caller."""

    def test_a_meta_tool_is_absent_from_allowed_even_with_no_requires(self):
        caps = resolve(snapshot({}), [spec(name='find_capability', requires=(), meta=True)])
        self.assertFalse(caps.allows('find_capability'))
        self.assertEqual(caps.allowed, ())

    def test_a_meta_tool_is_absent_from_denied_too(self):
        # Not merely "not allowed" -- it must not appear in `denied` either,
        # or a refusal message would describe a permission that does not
        # actually govern this tool.
        caps = resolve(snapshot({}), [spec(name='find_capability', requires=(), meta=True)])
        self.assertEqual(caps.denied, ())

    def test_a_caller_with_a_real_ability_is_unaffected_by_a_meta_tool_alongside_it(self):
        caps = resolve(
            snapshot({'employee-leave': ['view']}),
            [spec(), spec(name='find_capability', requires=(), meta=True)],
        )
        self.assertEqual([s.name for s in caps.allowed], ['thing'])

    def test_the_executor_runs_a_meta_tool_despite_it_never_being_allowed(self):
        meta = spec(name='find_capability', requires=(), meta=True,
                    handler=lambda arguments, context: ok('found it'))
        caps = resolve(snapshot({}), [meta])
        context = ToolContext(user=None, user_token='t', conversation_id='c', access=caps.access)

        with mock.patch('agent.tools.executor.get_tool', return_value=meta):
            result = execute({'name': 'find_capability', 'arguments': {}}, caps, context, STANDARD)

        self.assertEqual(result.status, Status.OK)
        self.assertEqual(result.text, 'found it')

    def test_a_non_meta_tool_still_needs_the_permission_check(self):
        # The bypass in the executor is specific to spec.meta -- confirms it
        # does not accidentally widen to every tool with requires=().
        free = spec(name='free_thing', requires=())
        caps = resolve(snapshot({}), [])  # 'free_thing' never resolved, so never allowed
        context = ToolContext(user=None, user_token='t', conversation_id='c', access=caps.access)

        with mock.patch('agent.tools.executor.get_tool', return_value=free):
            result = execute({'name': 'free_thing', 'arguments': {}}, caps, context, STANDARD)

        self.assertEqual(result.status, Status.DENIED)


class WriteCeilingTests(SimpleTestCase):
    """What must agree before anything is written.

    This used to be "three things", one of which was the model tier: no write of
    any kind below STANDARD. That rule has been deliberately replaced, and it is
    worth recording what was given up and what was not, because the change looks
    from a distance like a relaxation.

    What was given up: the tier no longer gates a write that asks first. A 3B
    model may offer to apply for leave.

    What was not: the model still cannot *write*. A confirmed tool's handler is
    unreachable from here -- the executor runs its preview and returns a card,
    and only :mod:`agent.tools.confirmed`, driven by a click, ever runs the
    handler. So the thing the old rule was protecting (a small model narrating
    itself into a leave request) is protected by a mechanism rather than by a
    number, and `test_a_confirmed_write_never_reaches_its_handler` is the test
    that says so.
    """

    def test_a_confirmed_write_is_offered_even_on_a_minimal_model(self):
        """The change. A card is safe at any tier, because a card is not a write."""
        tool = spec(mutating=True, confirm=Confirm.ALWAYS)
        caps = resolve(snapshot({'employee-leave': ['view']}), [tool], budget=MINIMAL)
        self.assertEqual(caps.names, ['thing'])

    def test_an_unconfirmed_write_is_denied_at_every_tier(self):
        """Including ADVANCED. Skipping the question is not a thing a better
        model earns; the confirmation is for the user, not for the model."""
        tool = spec(mutating=True, confirm=Confirm.NEVER)
        for budget in (MINIMAL, STANDARD, ADVANCED):
            caps = resolve(snapshot({'employee-leave': ['view']}), [tool], budget=budget)
            self.assertEqual(caps.names, [], f'offered at {budget.tier}')

    def test_a_write_tool_is_denied_while_access_is_degraded(self):
        """HRM unreachable means the permission view may be stale.

        Reading from a stale view is a small risk. Writing from one is not, so
        it is refused even at a tier that allows writes -- and even with a
        confirmation, because a card is only as good as the "you may do this"
        behind it.
        """
        tool = spec(mutating=True)
        caps = resolve(snapshot({'employee-leave': ['view']}, degraded=True), [tool],
                       budget=STANDARD)
        self.assertEqual(caps.names, [])
        self.assertIn('unreachable', caps.denied[0][1][0])

    def test_the_executor_refuses_an_unconfirmed_write_even_if_it_were_offered(self):
        """The last line, for the case where something above it went wrong."""
        tool = spec(mutating=True, confirm=Confirm.NEVER)
        caps = resolve(snapshot({'employee-leave': ['view']}), [tool], budget=None)
        context = ToolContext(user=None, user_token='t', conversation_id='c',
                              access=caps.access)

        with mock.patch('agent.tools.executor.get_tool', return_value=tool):
            result = execute({'name': 'thing', 'arguments': {}},
                             caps, context, MINIMAL)

        self.assertEqual(result.status, Status.REFUSED)

    def test_a_confirmed_write_never_reaches_its_handler(self):
        """The load-bearing one.

        The model calls the tool; the *preview* runs; the handler does not. If
        this ever passes while ``ran`` is True, the two-phase write has
        collapsed back into a one-phase write and every tier is writing off the
        model's own initiative.
        """
        ran = []
        tool = spec(
            mutating=True,
            handler=lambda arguments, context: ran.append(True) or ok('written'),
        )
        caps = resolve(snapshot({'employee-leave': ['view']}), [tool], budget=MINIMAL)
        context = ToolContext(user=None, user_token='t', conversation_id='c',
                              access=caps.access)

        with mock.patch('agent.tools.executor.get_tool', return_value=tool):
            result = execute({'name': 'thing', 'arguments': {}},
                             caps, context, MINIMAL)

        self.assertEqual(result.status, Status.PROPOSED)
        self.assertEqual(ran, [], 'the handler ran without a confirmation')
        self.assertFalse(result.performed_write)
        self.assertFalse(result.is_evidence)

    def test_the_card_carries_the_cleaned_arguments_not_the_models(self):
        """What runs on the click is what was validated when the card was built.

        The model decorates calls with invented arguments constantly, and
        ``employee_id`` is reserved precisely so it cannot choose whose leave
        this is. Dropping it at check 3 would be pointless if it were then
        stored on the card.
        """
        tool = spec(mutating=True)
        caps = resolve(snapshot({'employee-leave': ['view']}), [tool], budget=MINIMAL)
        context = ToolContext(user=None, user_token='t', conversation_id='c',
                              access=caps.access)

        with mock.patch('agent.tools.executor.get_tool', return_value=tool):
            result = execute(
                {'name': 'thing', 'arguments': {'employee_id': 'somebody-else'}},
                caps, context, MINIMAL,
            )

        self.assertEqual(result.interaction.tool_name, 'thing')
        self.assertNotIn('employee_id', result.interaction.arguments)


class LocationScopeTests(SimpleTestCase):
    """The location filter comes from HRM's answer, never from the model."""

    GAZIPUR = {'id': 3, 'name': 'Gazipur Plant', 'company_id': 4}
    SAVAR = {'id': 7, 'name': 'Savar Site', 'company_id': 4}

    def setUp(self):
        self.seen = {}

        def handler(arguments, context):
            self.seen['location_ids'] = context.location_ids
            self.seen['arguments'] = dict(arguments)
            return ok('counted')

        self.tool = spec(
            name='attendance', requires=(('record-attendance', 'view'),),
            scope=Scope.LOCATION, handler=handler,
        )
        self.access = snapshot(
            {'record-attendance': ['view']}, locations=(self.GAZIPUR, self.SAVAR),
        )
        self.caps = resolve(self.access, [self.tool])
        self.context = ToolContext(
            user=None, user_token='t', conversation_id='c',
            access=self.access, company_reference_id=4,
        )

    def _run(self, arguments):
        with mock.patch('agent.tools.executor.get_tool', return_value=self.tool):
            return execute({'name': 'attendance', 'arguments': arguments},
                           self.caps, self.context, STANDARD)

    def test_every_permitted_location_is_passed_when_none_is_named(self):
        result = self._run({})
        self.assertEqual(result.status, Status.OK)
        self.assertEqual(self.seen['location_ids'], (3, 7))

    def test_naming_a_permitted_location_narrows_to_it(self):
        self._run({'location': 'Savar'})
        self.assertEqual(self.seen['location_ids'], (7,))

    def test_naming_a_location_they_cannot_see_is_refused(self):
        result = self._run({'location': 'Chattogram Depot'})
        self.assertEqual(result.status, Status.REFUSED)
        # And it names what they *can* see, so the refusal is usable.
        self.assertIn('Gazipur Plant', result.text)

    def test_an_injected_location_ids_argument_is_ignored(self):
        """The reserved arguments are the scope controls.

        A model that emits ``location_ids: [1,2,3,4,5]`` -- having seen the
        shape in a previous tool result, or having simply made it up -- must not
        be able to widen its own reach. The value is dropped, not honoured and
        not rejected.
        """
        self._run({'location_ids': [1, 2, 3, 4, 5]})
        self.assertEqual(self.seen['location_ids'], (3, 7))
        self.assertNotIn('location_ids', self.seen['arguments'])

    def test_someone_with_no_locations_is_not_offered_the_tool_at_all(self):
        caps = resolve(snapshot({'record-attendance': ['view']}), [self.tool])
        self.assertEqual(caps.names, [])

    def test_the_answer_says_which_locations_it_covers(self):
        result = self._run({})
        self.assertIn('Gazipur Plant', result.scope_note)
        self.assertIn('Savar Site', result.scope_note)
        self.assertIn('Scope:', result.for_model())

    def test_locations_are_filtered_by_company(self):
        """Two companies' sites must not be mixed into one filter."""
        elsewhere = {'id': 9, 'name': 'Other Co Yard', 'company_id': 11}
        access = snapshot({'record-attendance': ['view']},
                          locations=(self.GAZIPUR, elsewhere))
        self.assertEqual([loc['id'] for loc in access.locations_in(4)], [3])


class ExecutorGuardTests(SimpleTestCase):
    """What happens when the model asks for something it should not have."""

    def setUp(self):
        self.caps = resolve(snapshot({'employee-leave': ['view']}), [spec()])
        self.context = ToolContext(user=None, user_token='t', conversation_id='c',
                                   access=self.caps.access)

    def test_an_invented_tool_name_is_reported_as_having_no_ability(self):
        result = execute({'name': 'apply_leave', 'arguments': {}},
                         self.caps, self.context, STANDARD)
        self.assertEqual(result.status, Status.INVALID)
        self.assertIn('no tool called', result.text)
        self.assertIn('no ability', result.text)

    def test_a_tool_the_caller_lost_access_to_is_denied_not_run(self):
        """A name carried over from an earlier turn, after a revocation."""
        other = spec(name='payroll', requires=(('payroll', 'view'),))
        caps = resolve(snapshot({'employee-leave': ['view']}), [spec(), other])

        with mock.patch('agent.tools.executor.get_tool', return_value=other):
            result = execute({'name': 'payroll', 'arguments': {}},
                             caps, self.context, STANDARD)

        self.assertEqual(result.status, Status.DENIED)

    def test_a_handler_that_raises_becomes_unavailable_not_success(self):
        boom = spec(handler=mock.Mock(side_effect=RuntimeError('kaboom')))
        caps = resolve(snapshot({'employee-leave': ['view']}), [boom])

        with mock.patch('agent.tools.executor.get_tool', return_value=boom):
            result = execute({'name': 'thing', 'arguments': {}},
                             caps, self.context, STANDARD)

        self.assertEqual(result.status, Status.UNAVAILABLE)
        self.assertFalse(result.is_evidence)

    def test_a_model_written_argument_is_coerced_rather_than_rejected(self):
        captured = {}

        def handler(arguments, context):
            captured.update(arguments)
            return ok('fine')

        tool = ToolSpec(
            name='thing', description='d', summary='s', handler=handler,
            parameters={
                'type': 'object',
                'properties': {'year': {'type': 'integer'}},
                'required': [],
            },
            requires=(('employee-leave', 'view'),),
        )
        caps = resolve(snapshot({'employee-leave': ['view']}), [tool])

        with mock.patch('agent.tools.executor.get_tool', return_value=tool):
            execute({'name': 'thing', 'arguments': {'year': '2026', 'junk': 'x'}},
                    caps, self.context, STANDARD)

        self.assertEqual(captured, {'year': 2026})
