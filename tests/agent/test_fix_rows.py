"""Fixing rejected rows, and the line between correcting and guessing.

An import does not end when the job does. Sixty-seven BOQ lines go in, eighteen
come back saying `Unit "Sqm" was not found for this company`, and the company
does hold that unit — spelled `Sq.m`. Nothing is wrong with the data except a
full stop, and until this tool existed the answer was "open the spreadsheet
you do not have and upload it again".

What is pinned here is mostly the **restraint**. The tool corrects a value only
when exactly one entry in ERP's own list can be what it meant:

* punctuation and case are not a difference — `Sqm` is `Sq.m`;
* a substring is *not* a match. `m` is inside `mm`, `MT` and `Meter of Weld`,
  and a BOQ line measured in the wrong one of those is a mistake nobody
  catches by reading a total;
* two equally good matches is not a match either;
* anything that is not a lookup — a duplicate reference, a bad number — is a
  judgement call and is left for a person, named on the card.

The model never chooses a value. The matching is `_squash` over ERP's rows.
"""
from unittest import mock

from django.test import SimpleTestCase

from agent.tools.catalog.erp import fix_rows
from agent.tools.results import Status

#: A real-shaped job id. `job` is validated now, because the model has been
#: seen answering it with the attached file's name.
JOB = '3424b6cd-ab80-4fd5-8df1-67c1dff4ca23'

#: A real catalogue, duplicate spellings and all — this company genuinely
#: holds both `Sq.m` and `Sq. m`, which is why `_resolve` has to report
#: candidates rather than pick.
MESSY = [
    {'value': 'Sq.m', 'label': 'Sq.m'},
    {'value': 'Sq. m', 'label': 'Sq. m'},
    {'value': 'm', 'label': 'm'},
    {'value': 'mm', 'label': 'mm'},
    {'value': 'MT', 'label': 'MT'},
    {'value': 'Meter of Weld', 'label': 'Meter of Weld'},
]

#: The same list with the duplicate resolved, for the ordinary case.
UOMS = [entry for entry in MESSY if entry['value'] != 'Sq. m']


def form(rows, references=None, columns=None):
    return {
        'columns': {'rows': columns or [
            {'key': 'unit_code', 'header': 'Unit', 'reference': 'uoms'},
            {'key': 'reference_to_client_BOQ', 'header': 'Client BOQ Reference'},
            {'key': 'quantity', 'header': 'Quantity'},
        ]},
        'references': references or {'uoms': {'rows': UOMS, 'truncated': False}},
        'rows': rows,
    }


def rejected(number, values, field, message='nope'):
    return {'id': f'r{number}', 'row_number': number, 'values': values,
            'errors_list': [{'field': field, 'message': message}]}


class MatchingOneValueTests(SimpleTestCase):

    def test_punctuation_and_case_are_not_a_difference(self):
        self.assertEqual(fix_rows._one_match(UOMS, 'Sqm')['value'], 'Sq.m')
        self.assertEqual(fix_rows._one_match(UOMS, 'SQ.M')['value'], 'Sq.m')

    def test_an_exact_value_wins_over_a_squashed_one(self):
        """`Sq. m` and `Sq.m` both squash to `sqm`, so without the exact pass
        a value that is already correct would be ambiguous."""
        self.assertEqual(fix_rows._one_match(MESSY, 'Sq. m')['value'], 'Sq. m')

    def test_a_catalogue_holding_both_spellings_is_reported_not_guessed(self):
        """The real case. Picking one would be a coin flip on a unit."""
        match, candidates = fix_rows._resolve(MESSY, 'Sqm')
        self.assertIsNone(match)
        self.assertEqual({c['value'] for c in candidates}, {'Sq.m', 'Sq. m'})

    def test_a_substring_is_not_a_match(self):
        """`m` is inside `mm`, `MT` and `Meter of Weld`. Budgeting a line in
        millimetres instead of metres is not visible in a total."""
        self.assertEqual(fix_rows._one_match(UOMS, 'm')['value'], 'm')
        self.assertIsNone(fix_rows._one_match(UOMS, 'Lin. Meter'))

    def test_two_equally_good_matches_is_not_a_match(self):
        pair = [{'value': 'Cu.m'}, {'value': 'Cum'}]
        self.assertIsNone(fix_rows._one_match(pair, 'CUM'))

    def test_nothing_matches_nothing(self):
        self.assertIsNone(fix_rows._one_match(UOMS, ''))
        self.assertIsNone(fix_rows._one_match(UOMS, 'furlong'))


class WorkingOutTheCorrectionsTests(SimpleTestCase):

    def test_a_lookup_value_is_corrected_in_place(self):
        rows, asks, stuck, changes = fix_rows._corrections(form([
            rejected(4, {'unit_code': 'Sqm', 'quantity': '10'}, 'unit_code'),
        ]))
        self.assertEqual(rows, [{'values': {'unit_code': 'Sq.m', 'quantity': '10'},
                                 'pending': []}])
        self.assertEqual(stuck, [])
        self.assertEqual(asks, [])
        self.assertEqual(changes, [('Unit', 'Sqm', 'Sq.m')])

    def test_a_field_with_no_reference_list_is_left_for_a_person(self):
        """A duplicate client reference is a decision about the document, not
        a spelling ERP can settle."""
        rows, asks, stuck, _changes = fix_rows._corrections(form([
            rejected(52, {'reference_to_client_BOQ': 'LGED 4.13'},
                     'reference_to_client_BOQ',
                     'Duplicate BOQ Header Code, Client BOQ Reference.'),
        ]))
        self.assertEqual(rows, [])
        self.assertEqual(stuck[0]['row_number'], 52)
        self.assertIn('Duplicate', stuck[0]['why'])

    def test_an_unmatchable_lookup_is_left_too(self):
        rows, asks, stuck, _changes = fix_rows._corrections(form([
            rejected(21, {'unit_code': 'Lin. Meter'}, 'unit_code'),
        ]))
        self.assertEqual(rows, [])
        self.assertEqual(asks, [])
        self.assertEqual(stuck[0]['row_number'], 21)

    def test_an_ambiguous_lookup_becomes_a_question(self):
        """Not a dead end and not a guess. Which of two spellings a company
        uses is exactly what the person knows and this module does not."""
        rows, asks, stuck, _changes = fix_rows._corrections(form(
            [rejected(4, {'unit_code': 'Sqm'}, 'unit_code')],
            references={'uoms': {'rows': MESSY, 'truncated': False}},
        ))
        self.assertEqual(stuck, [])
        self.assertEqual(len(asks), 1)
        self.assertEqual(asks[0]['was'], 'Sqm')
        self.assertEqual(set(asks[0]['candidates']), {'Sq.m', 'Sq. m'})
        # The row still travels, with the field left as it was until answered.
        self.assertEqual(rows[0]['pending'], [['unit_code', 'Sqm']])

    def test_the_same_ambiguity_across_rows_is_asked_once(self):
        """Eighteen rows written `Sqm` is one question. Asking it eighteen
        times is how a feature meant to save work creates it."""
        _rows, asks, _stuck, _changes = fix_rows._corrections(form(
            [rejected(n, {'unit_code': 'Sqm'}, 'unit_code') for n in (4, 14, 15)],
            references={'uoms': {'rows': MESSY, 'truncated': False}},
        ))
        self.assertEqual(len(asks), 1)
        self.assertEqual(asks[0]['rows'], 3)

    def test_a_row_is_all_or_nothing(self):
        """One field fixed and one not is still a row that will be rejected,
        so sending it would be spending a validation round to learn that."""
        row = rejected(9, {'unit_code': 'Sqm', 'quantity': 'x'}, 'unit_code')
        row['errors_list'].append({'field': 'quantity', 'message': 'not a number'})
        rows, _asks, stuck, _changes = fix_rows._corrections(form([row]))
        self.assertEqual(rows, [])
        self.assertEqual(stuck[0]['row_number'], 9)

    def test_untouched_values_travel_with_the_row(self):
        """ERP replaces the row wholesale; it does not merge. A field left out
        here is a field cleared there."""
        rows, _asks, _stuck, _changes = fix_rows._corrections(form([
            rejected(4, {'unit_code': 'Sqm', 'item_name': 'Excavation',
                         'quantity': '40000.000'}, 'unit_code'),
        ]))
        self.assertEqual(rows[0]['values']['item_name'], 'Excavation')
        self.assertEqual(rows[0]['values']['quantity'], '40000.000')


class CountingThemForTheCardTests(SimpleTestCase):

    def test_the_same_correction_across_many_rows_is_one_line(self):
        """Eighteen rows rejected for `Sqm` is one decision, not eighteen, and
        a card listing it eighteen times is one nobody reads."""
        summary = fix_rows._summarise(
            [('Unit', 'Sqm', 'Sq.m')] * 13 + [('Unit', 'Rmt', 'm')] * 2,
        )
        self.assertEqual(summary[0], ('Unit', 'Sqm', 'Sq.m', 13))
        self.assertEqual(summary[1], ('Unit', 'Rmt', 'm', 2))


class TheToolItselfTests(SimpleTestCase):

    def _preview(self, payload, arguments=None):
        with mock.patch('agent.tools.catalog.erp.fix_rows.get') as getter, \
                mock.patch('agent.tools.catalog.erp.fix_rows.resolve_company',
                           return_value='erp-uuid-1'):
            getter.return_value = {'data': payload}
            return fix_rows.fix_rows_preview(
                arguments or {'job': JOB, 'kind': 'boq-item'}, mock.Mock())

    def test_it_proposes_rather_than_writes(self):
        result = self._preview(form([
            rejected(4, {'unit_code': 'Sqm'}, 'unit_code'),
        ]))
        self.assertEqual(result.status, Status.PROPOSED)
        self.assertFalse(result.performed_write)
        self.assertEqual(result.interaction.arguments['rows'],
                         [{'values': {'unit_code': 'Sq.m'}, 'pending': []}])

    def test_rows_that_need_a_person_are_warned_about_not_hidden(self):
        result = self._preview(form([
            rejected(4, {'unit_code': 'Sqm'}, 'unit_code'),
            rejected(52, {'reference_to_client_BOQ': 'X'},
                     'reference_to_client_BOQ', 'Duplicate.'),
        ]))
        self.assertTrue(any('row 52' in w for w in result.interaction.warnings))

    def test_nothing_fixable_is_said_plainly_with_no_card(self):
        """Offering a confirmation that would send nothing is worse than an
        answer: the user clicks it and learns nothing happened."""
        result = self._preview(form([
            rejected(52, {'reference_to_client_BOQ': 'X'},
                     'reference_to_client_BOQ', 'Duplicate.'),
        ]))
        self.assertEqual(result.status, Status.OK)
        self.assertIsNone(result.interaction)

    def test_an_import_with_nothing_rejected_is_empty_not_an_error(self):
        result = self._preview(form([]))
        self.assertEqual(result.status, Status.EMPTY)

    def test_an_unknown_kind_is_refused(self):
        result = self._preview(form([]), {'kind': 'payroll', 'job': JOB})
        self.assertEqual(result.status, Status.INVALID)

    def test_the_click_posts_the_stored_rows_not_anything_new(self):
        with mock.patch('agent.tools.catalog.erp.fix_rows.post') as poster:
            poster.return_value = {'data': {'id': 'job-2'}}
            result = fix_rows.fix_rows(
                {'prefix': '/api/x/bulk', 'job_id': 'job-1',
                 'rows': [{'values': {'unit_code': 'Sq.m'}, 'pending': []}]},
                mock.Mock())
        self.assertEqual(result.status, Status.OK)
        self.assertIn('/job-1/fix/submit/', poster.call_args.args[0])
        self.assertEqual(poster.call_args.args[2], {'rows': [{'unit_code': 'Sq.m'}]})
        self.assertEqual(result.data['bulk_job_id'], 'job-2')


class AnsweringTheQuestionTests(SimpleTestCase):
    """The answers are applied on the server, to the rows it stored.

    Same rule as every other card: the browser says "the user chose `fix` and
    answered these fields", never "write this row". A response carrying rows of
    its own is ignored, because the arguments that decide what is written are
    the ones put away when the card was built.
    """

    def _click(self, **extra):
        stored = {
            'prefix': '/api/x/bulk', 'job_id': 'job-1',
            'asks': [{'field': 'unit_code', 'header': 'Unit', 'was': 'Sqm',
                      'candidates': ['Sq.m', 'Sq. m'], 'rows': 2}],
            'rows': [
                {'values': {'unit_code': 'Sqm', 'quantity': '1'},
                 'pending': [['unit_code', 'Sqm']]},
                {'values': {'unit_code': 'Sqm', 'quantity': '2'},
                 'pending': [['unit_code', 'Sqm']]},
            ],
        }
        stored.update(extra)
        with mock.patch('agent.tools.catalog.erp.fix_rows.post') as poster:
            poster.return_value = {'data': {'id': 'job-2'}}
            result = fix_rows.fix_rows(stored, mock.Mock())
        return result, poster

    def test_one_answer_settles_every_row_that_asked_it(self):
        result, poster = self._click(choice_0='Sq.m')
        self.assertEqual(result.status, Status.OK)
        sent = poster.call_args.args[2]['rows']
        self.assertEqual([row['unit_code'] for row in sent], ['Sq.m', 'Sq.m'])
        # And the values that were never in question travel untouched.
        self.assertEqual([row['quantity'] for row in sent], ['1', '2'])

    def test_an_unanswered_question_holds_its_rows_back(self):
        """Sending them unchanged would spend a validation round to be told
        the same thing again."""
        result, poster = self._click()
        self.assertEqual(result.status, Status.INVALID)
        poster.assert_not_called()

    def test_rows_that_asked_nothing_go_anyway(self):
        result, poster = self._click(
            rows=[{'values': {'unit_code': 'Sq.m'}, 'pending': []},
                  {'values': {'unit_code': 'Sqm'},
                   'pending': [['unit_code', 'Sqm']]}],
        )
        self.assertEqual(result.status, Status.OK)
        self.assertEqual(poster.call_args.args[2]['rows'],
                         [{'unit_code': 'Sq.m'}])
        self.assertIn('1 row(s) were left out', result.text)


class WhereTheCorrectionsLandTests(SimpleTestCase):
    """"Sent for checking" has to end on the screen that shows them.

    Corrections are queued, not saved: ERP checks them and stops at VALIDATED
    waiting for a person, exactly as the original import did. So the redirect
    goes to the **job** — the detail page with its bulk modal open on it, where
    the confirm button and the per-row reasons are — and not to the BOQ, which
    at that moment still shows nothing new.

    The destination is worked out at preview time, while the form and the rows
    are in hand. After the click there is nothing left to look it up from: the
    new job knows its own id, not which BOQ it belongs to.
    """

    def test_a_boq_import_resolves_its_header_for_the_link(self):
        form_payload = form([rejected(4, {'unit_code': 'Sqm',
                                          'boq_header_code': 'BOQH-1'},
                                      'unit_code')])
        with mock.patch('agent.tools.catalog.erp.fix_rows.get') as getter:
            getter.return_value = {'boq_headers': [
                {'code': 'BOQH-1', 'id': '204'},
            ]}
            found = fix_rows._destination(
                mock.Mock(), 'boq-item', form_payload, 'erp-uuid-1',
                [{'values': {'boq_header_code': 'BOQH-1'}}],
            )
        self.assertEqual(found, ('boq', '204'))

    def test_a_budget_import_takes_its_header_from_the_jobs_params(self):
        payload = {'job': {'params': {'budget_header_id': 'bud-9'}}}
        self.assertEqual(
            fix_rows._destination(mock.Mock(), 'budget-item', payload,
                                  'erp-uuid-1', []),
            ('budget', 'bud-9'),
        )

    def test_a_header_that_cannot_be_resolved_is_no_link_not_a_wrong_one(self):
        with mock.patch('agent.tools.catalog.erp.fix_rows.get') as getter:
            getter.return_value = {'boq_headers': []}
            found = fix_rows._destination(
                mock.Mock(), 'boq-item', form([]), 'erp-uuid-1',
                [{'values': {'boq_header_code': 'BOQH-MISSING'}}],
            )
        self.assertIsNone(found)

    def test_the_link_is_the_job_and_is_marked_a_record(self):
        """`record` is what `runtime._navigation` follows. Without it the link
        is in the transcript and the user is still where they were."""
        link = fix_rows._link(('boq', '204'), 'erp-uuid-1', 'job-2')
        self.assertEqual(
            link['href'],
            '/project-management/boq-management/boq-items/'
            '204?company_id=erp-uuid-1&bulk_job=job-2',
        )
        self.assertTrue(link['record'])

    def test_no_destination_means_no_redirect(self):
        self.assertIsNone(fix_rows._link(None, 'erp-uuid-1', 'job-2'))

    def test_the_click_returns_the_job_link_first(self):
        with mock.patch('agent.tools.catalog.erp.fix_rows.post') as poster:
            poster.return_value = {'data': {'id': 'job-2'}}
            result = fix_rows.fix_rows({
                'prefix': '/api/x/bulk', 'job_id': 'job-1',
                'company_id': 'erp-uuid-1', 'destination': ['boq', '204'],
                'rows': [{'values': {'unit_code': 'Sq.m'}, 'pending': []}],
            }, mock.Mock())
        first = result.references[0]
        self.assertIn('bulk_job=job-2', first['href'])
        self.assertTrue(first['record'])


class TheJobArgumentTests(SimpleTestCase):
    """A `job` that is not a job id is not a worse id — it is not one.

    Asked which import to fix, the model has answered with the **attached
    file's name**. ERP 404s on it and the user is told their import is
    unavailable, which is both wrong and unactionable: the import is right
    there. Dropping a non-id and falling back to the newest rejected job is
    what "my last import" meant anyway.
    """

    def _run(self, job, history=None, form_payload=None):
        with mock.patch('agent.tools.catalog.erp.fix_rows.get') as getter, \
                mock.patch('agent.tools.catalog.erp.fix_rows.resolve_company',
                           return_value='erp-uuid-1'):
            getter.side_effect = [
                {'jobs': history if history is not None
                 else [{'id': 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee',
                        'invalid_rows': 1}]},
                {'data': form_payload if form_payload is not None
                 else form([rejected(4, {'unit_code': 'Sqm'}, 'unit_code')])},
                {'boq_headers': []},
            ]
            result = fix_rows.fix_rows_preview(
                {'job': job, 'kind': 'boq-item'}, mock.Mock())
            return result, getter

    def test_a_file_name_is_ignored_and_the_newest_is_used(self):
        result, getter = self._run('Ataikula Rogunathpur RDPP.pdf')
        self.assertEqual(result.status, Status.PROPOSED)
        # The history call happened, which it would not have for a real id.
        self.assertIn('/history/', getter.call_args_list[0].args[0])

    def test_a_real_id_is_used_as_given(self):
        with mock.patch('agent.tools.catalog.erp.fix_rows.get') as getter, \
                mock.patch('agent.tools.catalog.erp.fix_rows.resolve_company',
                           return_value='erp-uuid-1'):
            getter.side_effect = [
                {'data': form([rejected(4, {'unit_code': 'Sqm'}, 'unit_code')])},
                {'boq_headers': []},
            ]
            fix_rows.fix_rows_preview({'job': JOB, 'kind': 'boq-item'},
                                      mock.Mock())
        self.assertIn(JOB, getter.call_args_list[0].args[0])
