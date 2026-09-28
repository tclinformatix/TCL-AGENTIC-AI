"""Naming a BOQ line, and the two codes that differ by one letter.

A user asked four times, in four different ways, for a budget on
`BOQI-PB2-0926-0006`. The line existed the whole time — 250 m² of facing panel
carriage at 550 — and every attempt came back "I couldn't find a BOQ line
matching that". Three separate faults stacked up, and each one alone was enough
to end the conversation:

* **`BOQH-` is a BOQ and `BOQI-` is a line on it.** Nothing in the tool knew
  that, so whichever parameter the model dropped the code into decided the
  outcome. In `boq_code` it became a filter for a BOQ with a line's code —
  which matches nothing, and reads to the user as "your item does not exist".
* **The disambiguation listed values it could not then search for.** When
  several lines matched, the old code printed their client references and asked
  the user to type one back. ERP's line search covered `code`, `item_name` and
  the unit — never `reference_to_client_BOQ`. So the user replied `40-520-30`,
  copied from the assistant's own sentence, and was told no such line existed.
* **A BOQ code that does not exist came back 500**, which the gateway reports
  as unreachable, which the assistant renders as "Nexora is not responding
  right now". The service was fine. The code was a line's.

The fix is structural rather than a better prompt: codes are sorted by their
own prefix, matching is exact and done here, and "several match" is a card
whose options carry the line's unique code — so answering it cannot fail the
way typing a reference back did.
"""
from unittest import mock

from django.test import SimpleTestCase

from agent.interactions import Kind, Stage
from agent.tools.catalog.erp import budget_build
from agent.tools.results import Status

#: Three lines off the BOQ this went wrong on, with the fields ERP really
#: returns. Two share an item name, which is what makes the choice necessary.
LINES = [
    {'id': 3058, 'code': 'BOQI-PB2-0926-0006',
     'reference_to_client_BOQ': 'RHD Basic Rate of Labour 10',
     'item_name': 'Carrying of Facing Panel (Skilled Labour)',
     'description': 'Carrying of facing panel', 'unit_symbol': 'm²',
     'quantity': '250.000', 'rate': '550.000', 'estimated_cost': '137500.000',
     'boq_header_code': 'BOQH-2609-0005', 'boq_header_pk': '205'},
    {'id': 3059, 'code': 'BOQI-PB2-0926-0007',
     'reference_to_client_BOQ': 'RHD Basic Rate of Labour 12',
     'item_name': 'Carrying of Facing Panel (UnSkilled Labour)',
     'description': 'Carrying of facing panel', 'unit_symbol': 'm²',
     'quantity': '250.000', 'rate': '350.000', 'estimated_cost': '87500.000',
     'boq_header_code': 'BOQH-2609-0005', 'boq_header_pk': '205'},
    {'id': 3060, 'code': 'BOQI-PB2-0926-0008',
     'reference_to_client_BOQ': 'MR',
     'item_name': 'H.C: of KATO Mobile Crane (Upto 5 Ton)',
     'description': 'Crane hire', 'unit_symbol': 'Hour',
     'quantity': '40.000', 'rate': '4500.000', 'estimated_cost': '180000.000',
     'boq_header_code': 'BOQH-2609-0005', 'boq_header_pk': '205'},
]


class WhichCodeIsWhichTests(SimpleTestCase):
    """`_identify` reads the prefix, not the parameter name."""

    def test_a_line_code_is_a_line_wherever_the_model_put_it(self):
        # The actual failure: the model chose `boq_code` for a BOQI- code.
        self.assertEqual(
            budget_build._identify('BOQI-PB2-0926-0006', ''),
            ('', 'BOQI-PB2-0926-0006', ''),
        )

    def test_a_boq_code_is_a_boq_wherever_the_model_put_it(self):
        self.assertEqual(
            budget_build._identify('', 'BOQH-2609-0005'),
            ('BOQH-2609-0005', '', ''),
        )

    def test_a_line_code_survives_being_paired_with_words(self):
        # "Create a budget for BOQI-PB2-0926-0006. Carrying of Facing Panel" —
        # both were sent, and the code is the half that identifies one row.
        header, line, text = budget_build._identify(
            'BOQI-PB2-0926-0006', 'Carrying of Facing Panel (Skilled Labour)')
        self.assertEqual(line, 'BOQI-PB2-0926-0006')
        self.assertEqual(text, 'Carrying of Facing Panel (Skilled Labour)')
        self.assertEqual(header, '')

    def test_case_and_spacing_do_not_hide_a_code(self):
        self.assertEqual(budget_build._identify('boqi-pb2-0926-0006', '')[1],
                         'boqi-pb2-0926-0006')

    def test_a_client_reference_is_words_not_a_code(self):
        # `4.07.05` and `RHD 05/01/03(i)` are free text in ERP. They must not
        # be mistaken for either generated code.
        self.assertEqual(budget_build._identify('', '4.07.05'),
                         ('', '', '4.07.05'))
        self.assertEqual(budget_build._identify('', 'RHD 05/01/03(i)'),
                         ('', '', 'RHD 05/01/03(i)'))

    def test_boqi_inside_a_description_is_not_a_code(self):
        self.assertEqual(
            budget_build._identify('', 'the BOQI-PB2-0926-0006 line')[2],
            'the BOQI-PB2-0926-0006 line',
        )


class PickingOneLineTests(SimpleTestCase):
    """Narrowing happens here, exactly, because ERP's search is a net."""

    def test_the_line_code_wins_outright(self):
        chosen, candidates = budget_build._pick(LINES, 'BOQI-PB2-0926-0006', '')
        self.assertEqual(chosen['id'], 3058)
        self.assertEqual(candidates, ())

    def test_a_client_reference_identifies_its_line(self):
        # The reply that used to dead-end: a reference copied back from the
        # assistant's own list.
        chosen, _ = budget_build._pick(LINES, '', 'RHD Basic Rate of Labour 12')
        self.assertEqual(chosen['id'], 3059)

    def test_an_item_name_identifies_its_line(self):
        chosen, _ = budget_build._pick(
            LINES, '', 'Carrying of Facing Panel (Skilled Labour)')
        self.assertEqual(chosen['id'], 3058)

    def test_matching_is_exact_never_a_substring(self):
        # `Carrying of Facing` is inside two item names and matches no field
        # outright. Picking either would budget skilled labour at the unskilled
        # rate, or the reverse, and the total would look entirely reasonable.
        chosen, candidates = budget_build._pick(
            LINES, '', 'Carrying of Facing')
        self.assertIsNone(chosen)
        self.assertEqual(len(candidates), 3)

    def test_a_shared_description_narrows_but_does_not_decide(self):
        # Both facing-panel lines carry the same description. Exact on that
        # field, so the field narrows to two — and two is still a question.
        chosen, candidates = budget_build._pick(
            LINES, '', 'Carrying of facing panel')
        self.assertIsNone(chosen)
        self.assertEqual({row['id'] for row in candidates}, {3058, 3059})

    def test_case_and_spacing_are_not_a_difference(self):
        chosen, _ = budget_build._pick(LINES, '', 'rhd  basic rate of labour 10')
        self.assertEqual(chosen['id'], 3058)

    def test_one_row_needs_no_name_at_all(self):
        chosen, _ = budget_build._pick(LINES[:1], '', '')
        self.assertEqual(chosen['id'], 3058)


class FindingTheLineTests(SimpleTestCase):
    """The three passes, against what ERP would really answer."""

    def find(self, answers, boq_code='', reference=''):
        calls = []

        def fake_get(path, context, params=None, timeout=None):
            calls.append(dict(params or {}))
            return {'results': answers.pop(0)}

        with mock.patch.object(budget_build, 'get', fake_get):
            found = budget_build._find_line(None, 1, boq_code, reference)
        return found, calls

    def test_a_line_code_is_looked_up_without_its_boq(self):
        # Pairing the code with a BOQ the model guessed at can only narrow it
        # wrongly. The code is unique company-wide.
        (line, problem, candidates), calls = self.find(
            [LINES[:1]], boq_code='BOQI-PB2-0926-0006')
        self.assertIsNone(problem)
        self.assertEqual(candidates, ())
        self.assertEqual(line['id'], 3058)
        self.assertEqual(calls[0].get('search'), 'BOQI-PB2-0926-0006')
        self.assertNotIn('boq_header_code', calls[0])

    def test_words_inside_a_boq_fall_back_to_the_whole_boq(self):
        # ERP's search finds nothing for those words; the second pass reads the
        # BOQ and matches here. This is what makes the tool work against a
        # deployment whose line search has not been widened yet.
        (line, problem, candidates), calls = self.find(
            [[], LINES],
            boq_code='BOQH-2609-0005',
            reference='Carrying of Facing Panel (UnSkilled Labour)',
        )
        self.assertIsNone(problem)
        self.assertEqual(line['id'], 3059)
        self.assertEqual(calls[0].get('search'),
                         'Carrying of Facing Panel (UnSkilled Labour)')
        self.assertNotIn('search', calls[1])
        self.assertEqual(calls[1].get('boq_header_code'), 'BOQH-2609-0005')

    def test_a_whole_boq_becomes_candidates_not_a_pick(self):
        (line, problem, candidates), _ = self.find(
            [LINES], boq_code='BOQH-2609-0005')
        self.assertIsNone(line)
        self.assertIsNone(problem)
        self.assertEqual(len(candidates), 3)

    def test_an_unknown_line_code_says_so_plainly(self):
        (line, problem, _), _ = self.find([[]], boq_code='BOQI-PB2-0926-9999')
        self.assertEqual(problem.status, Status.INVALID)
        self.assertIn('BOQI-PB2-0926-9999', problem.text)

    def test_erp_falling_over_is_not_a_missing_line(self):
        def boom(*args, **kwargs):
            raise RuntimeError('connection reset')

        with mock.patch.object(budget_build, 'get', boom):
            line, problem, _ = budget_build._find_line(
                None, 1, 'BOQH-2609-0005', '')
        self.assertEqual(problem.status, Status.UNAVAILABLE)


class TheWhichLineCardTests(SimpleTestCase):
    """Several matches is a card, and the card's answer always resolves."""

    def card(self, candidates=LINES):
        result = budget_build._which_one(
            tuple(candidates), {'boq_code': 'BOQH-2609-0005'}, 1)
        return result, result.interaction

    def test_it_proposes_rather_than_failing(self):
        result, card = self.card()
        self.assertEqual(result.status, Status.PROPOSED)
        self.assertEqual(card.kind, Kind.CHOICE)

    def test_answering_it_asks_the_next_question_and_writes_nothing(self):
        _, card = self.card()
        self.assertEqual(card.stage, Stage.PREVIEW)

    def test_every_option_carries_the_line_code(self):
        # Not the client reference. The reference is what the old sentence
        # asked the user to type back, and it was not searchable; the line code
        # is unique and `_pick` matches it first.
        _, card = self.card()
        ids = [option.id for option in card.options if option.id != 'decline']
        self.assertEqual(ids, ['BOQI-PB2-0926-0006', 'BOQI-PB2-0926-0007',
                               'BOQI-PB2-0926-0008'])

    def test_the_chosen_option_lands_in_item_reference(self):
        _, card = self.card()
        self.assertEqual(card.option_argument, 'item_reference')

    def test_the_labels_are_what_the_boq_prints(self):
        _, card = self.card()
        self.assertIn('RHD Basic Rate of Labour 10', card.options[0].label)

    def test_a_long_boq_is_capped_rather_than_dumped(self):
        many = [dict(LINES[0], id=n, code=f'BOQI-X-{n:04d}') for n in range(40)]
        _, card = self.card(many)
        offered = [o for o in card.options if o.id != 'decline']
        self.assertEqual(len(offered), budget_build.CHOICE_LIMIT)
        self.assertIn('40 lines match', card.summary)

    def test_it_never_names_a_line_in_the_text_for_the_model(self):
        result, _ = self.card()
        self.assertIn('Do NOT', result.text)
