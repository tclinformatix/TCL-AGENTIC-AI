"""``merge()`` is the whole of what makes "only Dhaka" mean something."""
from django.test import SimpleTestCase

from agent.grounding import TurnLedger
from agent.intent.policy import Decision
from agent.intent.spec import RequestSpec
from agent.work.state import empty, merge


class MergeTests(SimpleTestCase):
    def test_a_fresh_conversation_starts_from_empty(self):
        spec = RequestSpec.from_dict({'outcome': 'attendance last month', 'filters': {'period': 'last_month'}})
        state = merge(empty(), spec)
        self.assertEqual(state['outcome'], 'attendance last month')
        self.assertEqual(state['filters'], {'period': 'last_month'})

    def test_a_new_subject_resets_everything_the_old_turn_carried(self):
        old = merge(empty(), RequestSpec.from_dict({
            'outcome': 'attendance last month', 'filters': {'location': 'Dhaka', 'period': 'last_month'},
        }))
        new_subject = RequestSpec.from_dict({
            'outcome': 'apply for leave', 'continues_work': False,
        })
        state = merge(old, new_subject)
        self.assertEqual(state['filters'], {})
        self.assertEqual(state['outcome'], 'apply for leave')

    def test_only_dhaka_updates_the_location_filter_and_nothing_else(self):
        old = merge(empty(), RequestSpec.from_dict({
            'outcome': 'attendance summary',
            'filters': {'location': 'Gazipur', 'period': 'last_month'},
        }))
        followup = RequestSpec.from_dict({
            'continues_work': True, 'filters': {'location': 'Dhaka'},
        })
        state = merge(old, followup)
        self.assertEqual(state['filters'], {'location': 'Dhaka', 'period': 'last_month'})

    def test_a_continued_turn_with_no_new_outcome_keeps_the_old_one(self):
        old = merge(empty(), RequestSpec.from_dict({'outcome': 'attendance summary'}))
        followup = RequestSpec.from_dict({'continues_work': True})
        state = merge(old, followup)
        self.assertEqual(state['outcome'], 'attendance summary')

    def test_entities_merge_by_name_new_wins_on_a_clash(self):
        old = merge(empty(), RequestSpec.from_dict({
            'entities': [{'kind': 'location', 'text': 'Gazipur'}],
        }))
        followup = RequestSpec.from_dict({
            'continues_work': True,
            'entities': [{'kind': 'department', 'text': 'Gazipur'}, {'kind': 'person', 'text': 'Farhan'}],
        })
        state = merge(old, followup)
        by_text = {e['text']: e for e in state['entities']}
        self.assertEqual(by_text['Gazipur']['kind'], 'department')
        self.assertEqual(by_text['Farhan']['kind'], 'person')

    def test_pending_question_reflects_only_this_turns_decision(self):
        old = merge(empty(), RequestSpec.from_dict({}), decision=Decision(ask_field='period'))
        self.assertEqual(old['pending_question'], 'period')

        answered = merge(old, RequestSpec.from_dict({'continues_work': True}), decision=Decision())
        self.assertIsNone(answered['pending_question'])

    def test_completed_steps_accumulate_within_a_continued_thread(self):
        ledger = TurnLedger()
        ledger.entries = [{'tool': 'leave_balance', 'status': 'ok'}]
        first = merge(empty(), RequestSpec.from_dict({}), ledger=ledger)
        self.assertEqual(first['completed_steps'], ['leave_balance'])

        ledger2 = TurnLedger()
        ledger2.entries = [{'tool': 'my_leave_requests', 'status': 'ok'}]
        second = merge(first, RequestSpec.from_dict({'continues_work': True}), ledger=ledger2)
        self.assertEqual(second['completed_steps'], ['leave_balance', 'my_leave_requests'])

    def test_a_failed_call_is_not_a_completed_step(self):
        ledger = TurnLedger()
        ledger.entries = [{'tool': 'leave_balance', 'status': 'unavailable'}]
        state = merge(empty(), RequestSpec.from_dict({}), ledger=ledger)
        self.assertEqual(state['completed_steps'], [])

    def test_a_new_subject_resets_completed_steps_too(self):
        old = merge(empty(), RequestSpec.from_dict({}))
        old['completed_steps'] = ['leave_balance']
        state = merge(old, RequestSpec.from_dict({'continues_work': False}))
        self.assertEqual(state['completed_steps'], [])

    def test_no_ledger_is_handled_without_crashing(self):
        state = merge(empty(), RequestSpec.from_dict({}), ledger=None)
        self.assertEqual(state['completed_steps'], [])

    def test_evidence_ids_accumulate_within_a_continued_thread(self):
        ledger = TurnLedger()
        ledger.evidence_ids = ['aaaa']
        first = merge(empty(), RequestSpec.from_dict({}), ledger=ledger)
        self.assertEqual(first['evidence_ids'], ['aaaa'])

        ledger2 = TurnLedger()
        ledger2.evidence_ids = ['bbbb']
        second = merge(first, RequestSpec.from_dict({'continues_work': True}), ledger=ledger2)
        self.assertEqual(second['evidence_ids'], ['aaaa', 'bbbb'])

    def test_evidence_ids_from_this_turn_survive_a_new_subject(self):
        """Unlike completed_steps, a lookup this turn just made is not
        discarded just because it started a new subject -- see merge()'s
        docstring for why."""
        old = merge(empty(), RequestSpec.from_dict({}))
        old['evidence_ids'] = ['aaaa']

        ledger = TurnLedger()
        ledger.evidence_ids = ['bbbb']
        state = merge(old, RequestSpec.from_dict({'continues_work': False}), ledger=ledger)
        self.assertEqual(state['evidence_ids'], ['bbbb'])

    def test_no_ledger_leaves_evidence_ids_empty(self):
        state = merge(empty(), RequestSpec.from_dict({}), ledger=None)
        self.assertEqual(state['evidence_ids'], [])
