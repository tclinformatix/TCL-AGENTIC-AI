"""missing()/note_for(): did this turn's calls actually satisfy its actions."""
from django.test import SimpleTestCase

from agent.evidence import completion
from agent.intent.spec import RequestSpec
from agent.tools.results import ok, refused


def _spec(actions):
    return RequestSpec.from_dict({'actions': list(actions)})


def _call(**arguments):
    return {'name': 'query_dataset', 'arguments': arguments}


class MissingTests(SimpleTestCase):

    def test_query_alone_is_never_missing_anything(self):
        spec = _spec(['query'])
        self.assertEqual(completion.missing(spec, []), ())

    def test_compare_is_missing_with_no_calls_at_all(self):
        spec = _spec(['query', 'compare'])
        self.assertEqual(completion.missing(spec, []), ('compare',))

    def test_compare_is_missing_when_the_call_never_asked_for_it(self):
        spec = _spec(['compare'])
        calls = [(_call(dataset='attendance_summary'), ok('61.5%'))]
        self.assertEqual(completion.missing(spec, calls), ('compare',))

    def test_compare_is_satisfied_when_a_call_asked_and_got_evidence(self):
        spec = _spec(['compare'])
        calls = [(_call(dataset='attendance_summary', compare='previous_period'), ok('down 4 points'))]
        self.assertEqual(completion.missing(spec, calls), ())

    def test_compare_is_still_missing_if_the_compared_call_failed(self):
        """Asking for it is not the same as getting it."""
        spec = _spec(['compare'])
        calls = [(_call(compare='previous_period'), refused('HRM refused this.'))]
        self.assertEqual(completion.missing(spec, calls), ('compare',))

    def test_compare_satisfied_across_two_rounds_not_just_one(self):
        spec = _spec(['compare'])
        calls = [
            (_call(dataset='attendance_summary'), ok('61.5%')),
            (_call(dataset='attendance_summary', compare='previous_period'), ok('down 4 points')),
        ]
        self.assertEqual(completion.missing(spec, calls), ())

    def test_rank_is_missing_without_a_group_by(self):
        spec = _spec(['rank'])
        calls = [(_call(dataset='attendance_breakdown'), ok('by department'))]
        self.assertEqual(completion.missing(spec, calls), ('rank',))

    def test_rank_is_satisfied_by_a_grouped_evidence_call(self):
        spec = _spec(['rank'])
        calls = [(_call(dataset='attendance_breakdown', group_by='department'), ok('Audit worst'))]
        self.assertEqual(completion.missing(spec, calls), ())

    def test_report_is_never_missing_it_has_no_producer_yet(self):
        """A live-caught mistake, corrected the same round it shipped: see
        completion.py's module docstring for the exact real turn that showed
        why checking an action nothing can ever satisfy is worse than not
        checking it at all."""
        spec = _spec(['report'])
        calls = [(_call(), ok('some totals'))]
        self.assertEqual(completion.missing(spec, calls), ())

    def test_deliver_is_never_missing_it_has_no_producer_yet(self):
        spec = _spec(['deliver'])
        calls = [(_call(), ok('previewed'))]
        self.assertEqual(completion.missing(spec, calls), ())

    def test_a_reference_or_a_completed_write_does_not_change_that(self):
        """Not checked means not checked either way -- present or absent,
        report/deliver are never reported missing."""
        from agent.tools.results import Status, ToolResult
        spec = _spec(['report', 'deliver'])
        calls = [
            (_call(), ok('exported', references=({'label': 'Report', 'href': '/x'},))),
            (_call(), ToolResult(Status.OK, text='sent', mutating=True)),
        ]
        self.assertEqual(completion.missing(spec, calls), ())

    def test_several_missing_actions_preserve_the_specs_own_order(self):
        spec = _spec(['rank', 'compare'])
        self.assertEqual(completion.missing(spec, []), ('rank', 'compare'))

    def test_an_action_this_module_does_not_check_is_never_missing(self):
        spec = _spec(['create', 'update', 'explain', 'report', 'deliver'])
        self.assertEqual(completion.missing(spec, []), ())


class NoteForTests(SimpleTestCase):

    def test_nothing_missing_is_an_empty_note(self):
        self.assertEqual(completion.note_for(()), '')

    def test_one_missing_action_is_named(self):
        note = completion.note_for(('compare',))
        self.assertIn('comparison with another period or group', note)

    def test_several_missing_actions_are_all_named(self):
        note = completion.note_for(('compare', 'rank'))
        self.assertIn('comparison with another period or group', note)
        self.assertIn('a ranking by group', note)
