"""The review screen's API, and the pause it protects.

The whole document-reading feature rests on one property: **rows read by a
language model out of a scanned contract do not become ERP records until a
person has said so.** These tests are about that boundary rather than about
BOQs -- the reading itself is covered in `test_arithmetic` and `test_mapping`.

What is pinned:

* somebody else's extraction is **404**, not 403 -- a 403 confirms the id
  exists, which is itself information about them;
* committing sends rows to ERP's bulk engine and does **not** write BOQ items,
  so there is still a second pause on ERP's side;
* rows that failed the arithmetic check are left out unless asked for;
* rows edited in the browser are re-checked here, so editing is not a way
  round the check that exists to protect the person editing.
"""
import json
from unittest import mock

from django.urls import reverse

from boq_ingest.models import BOQExtraction
from conversations.models import Attachment, Conversation
from service_gateway.client import ServiceError, ServiceUnavailable

from ..conversations.test_api import MY_ID, THEIR_ID, AuthenticatedAPITestCase

CLEAN_ROW = {
    'reference_to_client_BOQ': '4.07.05', 'item_name': 'RCC pile concrete',
    'description': 'Cast-in-situ pile, 30 MPa', 'unit_code': 'Cum',
    'quantity': '1235.87', 'rate': '17430.89', 'estimated_cost': '',
    'flag': 'ok', 'flag_note': '', 'page': 2,
}
FLAGGED_ROW = {
    'reference_to_client_BOQ': '4.13.08', 'item_name': 'PVC pipe',
    'description': 'Providing and fixing 75 to 150mm PVC pipe',
    'unit_code': 'm', 'quantity': '39.02', 'rate': '2427.30',
    'estimated_cost': '', 'flag': 'amount_mismatch',
    'flag_note': 'The document says 216,072.18, but 39.02 x 2,427.30 is 94,713.25.',
    'page': 13,
}


class ReviewAPITestCase(AuthenticatedAPITestCase):

    def setUp(self):
        super().setUp()
        self.conversation = Conversation.objects.create(
            user_id=MY_ID, company_reference_id=4,
        )
        self.attachment = Attachment.objects.create(
            conversation=self.conversation, uploaded_by_id=MY_ID,
            original_name='BOQ.pdf', content_type='application/pdf',
            size_bytes=1024, file='attachments/x/y/z',
        )
        self.extraction = BOQExtraction.objects.create(
            attachment=self.attachment, conversation=self.conversation,
            user_id=MY_ID, status=BOQExtraction.Status.REVIEW,
            kind=BOQExtraction.Kind.SCANNED_PDF,
            # Stored when the read was started, from the card the user
            # confirmed. The browser never sends one.
            company_id='erp-uuid-1',
            pages_total=18, pages_done=18,
            rows=[dict(CLEAN_ROW), dict(FLAGGED_ROW)],
            totals={'line_count': 2, 'total': '21542251.65', 'needs_review': 1},
            warnings=['The lines read come to less than the document states.'],
        )

    def url(self, name, pk=None):
        return reverse(f'boq_ingest:{name}', args=[pk or self.extraction.pk])


class AccessTests(ReviewAPITestCase):

    def test_owner_can_read_it(self):
        response = self.client.get(self.url('extraction-detail'), **self.auth)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()['data']['rows']), 2)

    def test_somebody_elses_extraction_is_404_not_403(self):
        """A 403 confirms the id exists, which is information about them."""
        theirs = BOQExtraction.objects.create(
            attachment=self.attachment, conversation=self.conversation,
            user_id=THEIR_ID, status=BOQExtraction.Status.REVIEW,
        )
        for name in ('extraction-detail', 'extraction-status'):
            with self.subTest(name=name):
                response = self.client.get(self.url(name, theirs.pk), **self.auth)
                self.assertEqual(response.status_code, 404)

    def test_status_is_light_and_carries_no_rows(self):
        """Polled every second and a half while it reads; serialising forty
        rows each time to watch a counter move would be absurd."""
        response = self.client.get(self.url('extraction-status'), **self.auth)
        data = response.json()['data']
        self.assertEqual(data['pages_done'], 18)
        self.assertEqual(data['percent'], 100)
        self.assertNotIn('rows', data)

    def test_discarding_leaves_nothing_imported(self):
        response = self.client.delete(self.url('extraction-detail'), **self.auth)
        self.assertEqual(response.status_code, 204)
        self.extraction.refresh_from_db()
        self.assertEqual(self.extraction.status, BOQExtraction.Status.CANCELLED)


#: One open BOQ already on the chosen work. The default, because most of
#: these tests are about the rows rather than about which BOQ they land in.
EXISTING_BOQ = {'id': 'boq-uuid-1', 'code': 'BOQH-2609-0001',
                'title': 'Foundation BOQ', 'status': 'draft',
                'project_work_id': 'PW-1'}


BREAKDOWNS = {'work_breakdown': {'count': 2, 'next': None, 'results': [
    {'id': 11, 'code': 'WB-011', 'name': 'Piling', 'work_type_id': 1,
     'work_type__work_type': 'Civil'},
    {'id': 12, 'code': 'WB-012', 'name': 'Brick work', 'work_type_id': 1,
     'work_type__work_type': 'Civil'},
]}}


class CommitTests(ReviewAPITestCase):
    """Committing, and the BOQ the rows land in.

    The browser names a **work**, never a BOQ. ERP enforces one BOQ per work,
    so the work settles it: the server finds that work's BOQ or creates one.
    Trusting a BOQ code from the browser would let the review screen choose a
    BOQ belonging to another project.
    """

    def _commit(self, headers=(EXISTING_BOQ,), created=None, **body):
        body.setdefault('project_code', 'CE2E-369-11')
        body.setdefault('project_work_id', 'PW-1')
        # The review screen's "apply to all". Every line needs a work
        # breakdown; see WorkBreakdownIsMandatoryTests.
        body.setdefault('work_breakdown_code', 'WB-011')
        with mock.patch('boq_ingest.views.erp.get') as get, \
                mock.patch('boq_ingest.views.erp.post') as post:
            get.return_value = {'boq_headers': list(headers)}
            post.side_effect = [
                created or {'data': {'id': 'boq-new', 'code': 'BOQH-NEW-0001',
                                     'title': 'Piling'}},
                {'data': {'id': 'job-1', 'status': 'QUEUED'}},
            ] if not headers else [{'data': {'id': 'job-1', 'status': 'QUEUED'}}]
            response = self.client.post(
                self.url('extraction-commit'),
                data=json.dumps(body), content_type='application/json',
                **self.auth,
            )
        return response, post

    def test_commit_starts_an_erp_bulk_job_rather_than_writing_items(self):
        """The second pause. ERP validates every row and stops at VALIDATED;
        the import itself is a further, separate call."""
        response, post = self._commit()
        self.assertEqual(response.status_code, 202)

        endpoint = post.call_args.args[0]
        self.assertIn('/bulk/rows/json/', endpoint)
        payload = post.call_args.kwargs['data']
        self.assertEqual(payload['spec'], 'boq-item')

        self.extraction.refresh_from_db()
        self.assertEqual(self.extraction.status, BOQExtraction.Status.IMPORTED)
        self.assertEqual(self.extraction.bulk_job_id, 'job-1')

    def test_flagged_rows_are_left_out_unless_asked_for(self):
        """Silence means "import what is known good"."""
        _response, post = self._commit()
        rows = post.call_args.kwargs['data']['rows']
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['reference_to_client_BOQ'], '4.07.05')

    def test_flagged_rows_can_be_included_deliberately(self):
        _response, post = self._commit(include_flagged=True)
        self.assertEqual(len(post.call_args.kwargs['data']['rows']), 2)

    def test_review_metadata_never_reaches_erp(self):
        _response, post = self._commit()
        row = post.call_args.kwargs['data']['rows'][0]
        self.assertNotIn('flag', row)
        self.assertNotIn('page', row)
        self.assertEqual(row['boq_header_code'], 'BOQH-2609-0001')

    def test_edited_rows_are_rechecked_here(self):
        """A person correcting a rate must have the new figure checked the
        same way the original was. Otherwise editing is a way round the check
        that exists to protect them."""
        corrected = dict(FLAGGED_ROW)
        corrected['quantity'] = '89.02'      # the real figure
        corrected['amount'] = '216072.18'
        corrected.pop('flag')

        _response, post = self._commit(rows=[corrected])
        rows = post.call_args.kwargs['data']['rows']
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['quantity'], '89.02')

    def test_an_edit_that_is_still_wrong_is_still_excluded(self):
        still_wrong = dict(FLAGGED_ROW)
        still_wrong['amount'] = '216072.18'
        still_wrong.pop('flag')

        response, _post = self._commit(rows=[still_wrong])
        self.assertEqual(response.status_code, 400)
        self.assertIn('needs looking at', response.json()['error'])

    def test_committing_twice_is_refused(self):
        self._commit()
        response, _post = self._commit()
        self.assertEqual(response.status_code, 409)

    def test_committing_before_it_has_finished_reading_is_refused(self):
        self.extraction.touch(status=BOQExtraction.Status.READING)
        response, _post = self._commit()
        self.assertEqual(response.status_code, 409)

    def test_erp_being_down_imports_nothing_and_says_so(self):
        with mock.patch('boq_ingest.views.erp.get',
                        side_effect=ServiceUnavailable('down', service='erp')):
            response = self.client.post(
                self.url('extraction-commit'),
                data=json.dumps({'project_code': 'CE2E-369-11',
                                 'project_work_id': 'PW-1'}),
                content_type='application/json', **self.auth,
            )
        self.assertEqual(response.status_code, 503)
        self.extraction.refresh_from_db()
        self.assertEqual(self.extraction.status, BOQExtraction.Status.REVIEW)

    def test_erp_refusing_repeats_erps_own_words(self):
        """ERP refusing is ERP working correctly and telling us we asked
        wrongly. Its message is more useful than ours."""
        with mock.patch('boq_ingest.views.erp.get', side_effect=ServiceError(
                'BOQ Header Code "BOQH-NOPE" was not found for this company.',
                status_code=400, service='erp')):
            response = self.client.post(
                self.url('extraction-commit'),
                data=json.dumps({'project_code': 'CE2E-369-11',
                                 'project_work_id': 'PW-1'}),
                content_type='application/json', **self.auth,
            )
        self.assertEqual(response.status_code, 400)
        self.assertIn('BOQH-NOPE', response.json()['error'])

    def test_the_company_is_the_stored_one_not_the_browsers(self):
        """On the ERP side the company id *is* the scope check. Taking it from
        a review screen would let somebody import into a company by typing its
        id rather than by holding it."""
        _response, post = self._commit(company_id='erp-uuid-someone-else')
        self.assertEqual(post.call_args.kwargs['data']['company_id'],
                         'erp-uuid-1')

    def test_an_extraction_with_no_company_imports_nothing(self):
        """Rows read before the company was recorded. Guessing one is the
        failure this field exists to avoid."""
        self.extraction.touch(company_id='')
        response, post = self._commit()
        self.assertEqual(response.status_code, 409)
        post.assert_not_called()

    # ── Which BOQ the rows land in ───────────────────────────────────────

    def test_an_existing_open_boq_on_that_work_is_used(self):
        _response, post = self._commit()
        # One call only: the rows. Nothing was created.
        self.assertEqual(post.call_count, 1)
        self.assertEqual(post.call_args.kwargs['data']['rows'][0]['boq_header_code'],
                         'BOQH-2609-0001')

    def test_a_work_with_no_boq_gets_one_made_for_it(self):
        """The normal case, and the reason the picker asks for a work.

        A BOQ document *is* a BOQ. Requiring one to exist first made the
        common path the broken one — the person had to go and create an empty
        BOQ before they could fill it from the document in front of them.
        """
        response, post = self._commit(headers=(), boq_title='Piling')
        self.assertEqual(response.status_code, 202)
        self.assertEqual(post.call_count, 2)

        created = post.call_args_list[0]
        self.assertIn('create-boq-header', created.args[0])
        self.assertEqual(created.kwargs['data']['project_work'], 'PW-1')
        self.assertEqual(created.kwargs['data']['title'], 'Piling')

        # And the rows go onto the BOQ that was just made, not onto nothing.
        rows_sent = post.call_args_list[1].kwargs['data']['rows']
        self.assertEqual(rows_sent[0]['boq_header_code'], 'BOQH-NEW-0001')

    def test_the_new_boq_comes_back_so_the_panel_can_link_to_it(self):
        """It did not exist a moment ago, so the browser cannot know its id."""
        response, _post = self._commit(headers=(), boq_title='Piling')
        boq = response.json()['data']['boq']
        self.assertEqual(boq['code'], 'BOQH-NEW-0001')
        self.assertTrue(boq['created'])

    def test_an_untitled_new_boq_is_still_given_a_title(self):
        """ERP requires one, and a 400 after the rows were approved is a
        failure the person cannot act on."""
        _response, post = self._commit(headers=(), boq_title='')
        self.assertEqual(post.call_args_list[0].kwargs['data']['title'], 'BOQ')

    def test_a_closed_boq_is_refused_by_name_before_anything_is_sent(self):
        """ERP would refuse the rows anyway, one error per row and none of
        them saying which BOQ or why. Refusing here says both."""
        shut = dict(EXISTING_BOQ, status='approved')
        response, post = self._commit(headers=(shut,))
        self.assertEqual(response.status_code, 409)
        self.assertIn('BOQH-2609-0001', response.json()['error'])
        post.assert_not_called()
        self.extraction.refresh_from_db()
        self.assertEqual(self.extraction.status, BOQExtraction.Status.REVIEW)

    def test_the_browser_cannot_name_the_boq_at_all(self):
        """The work decides it. A BOQ code from a review screen could point at
        another project's BOQ, which is where the rows would then land."""
        _response, post = self._commit(boq_header_code='BOQH-SOMEONE-ELSE')
        self.assertEqual(post.call_args.kwargs['data']['rows'][0]['boq_header_code'],
                         'BOQH-2609-0001')

    def test_the_work_is_looked_up_within_the_stored_company(self):
        _response, post = self._commit()
        self.assertEqual(post.call_args.kwargs['data']['company_id'], 'erp-uuid-1')


class TargetsTests(ReviewAPITestCase):
    """What the review screen offers: projects, then that project's works.

    Not BOQs. Importing a BOQ document is the act that creates the BOQ, so a
    picker listing existing ones asked for the thing the person came to make
    — and showed an empty list for exactly the project they meant. ERP makes
    a BOQ `unique_together ['project', 'project_work']`, so naming the work
    settles it completely.

    Two calls because ERP's work list is per project and capped
    (`MetadataBuilder.add_project_works`), so a company-wide list is not
    available even in principle.

    Either way the list is ERP's own, fetched with the caller's token and
    scoped by the company stored on the extraction row.
    """

    def _get(self, project=None, payloads=None, error=None):
        query = f'?project={project}' if project else ''
        with mock.patch('boq_ingest.views.erp.get') as get:
            if error is not None:
                get.side_effect = error
            elif isinstance(payloads, list):
                # Works, the BOQs on them, then the project's work breakdowns.
                get.side_effect = [*payloads, BREAKDOWNS][:max(3, len(payloads))]
            else:
                get.return_value = payloads
            response = self.client.get(
                self.url('extraction-targets') + query, **self.auth)
        return response, get

    # ── Step one: the projects ───────────────────────────────────────────

    def test_it_lists_erps_projects_scoped_to_the_stored_company(self):
        response, get = self._get(payloads={'data': {'projects': [
            {'project_code': 'CE2E-369-11', 'project_name': 'Purbachal Bridge'},
        ]}})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(get.call_args.kwargs['params']['company_id'],
                         'erp-uuid-1')
        self.assertEqual(response.json()['data']['projects'],
                         [{'code': 'CE2E-369-11', 'name': 'Purbachal Bridge'}])

    def test_a_project_with_no_boq_is_still_offered(self):
        """The case the old picker could not express at all.

        It derived its projects from the BOQ list, so a project with no BOQ
        was invisible — and that is precisely the project somebody importing a
        BOQ document is most likely to mean.
        """
        response, _get = self._get(payloads={'projects': [
            {'project_code': 'NEW-1', 'project_name': 'Brand New'},
        ]})
        self.assertEqual([p['code'] for p in response.json()['data']['projects']],
                         ['NEW-1'])

    # ── Step two: the works, and the BOQ each already has ────────────────

    def test_works_carry_the_boq_they_already_have(self):
        response, _get = self._get('CE2E-369-11', payloads=[
            {'project_works': [
                {'project_work_id': 'PW-1', 'project_work_name': 'Foundation'},
                {'project_work_id': 'PW-2', 'project_work_name': 'Piling'},
            ]},
            {'boq_headers': [
                {'id': 'boq-1', 'code': 'BOQH-1', 'title': 'Foundation BOQ',
                 'status': 'draft', 'project_work_id': 'PW-1'},
            ]},
        ])
        self.assertEqual(response.status_code, 200)
        works = response.json()['data']['works']
        self.assertEqual(works[0]['boq']['code'], 'BOQH-1')
        self.assertTrue(works[0]['boq']['open'])
        # And the one with none says so, rather than being left off the list:
        # that work is importable, it just has no BOQ yet.
        self.assertIsNone(works[1]['boq'])

    def test_a_closed_boq_is_shown_but_marked_shut(self):
        """Hiding it leaves somebody hunting for a BOQ they know exists."""
        response, _get = self._get('CE2E-369-11', payloads=[
            {'project_works': [{'project_work_id': 'PW-1',
                                'project_work_name': 'Foundation'}]},
            {'boq_headers': [{'id': 'b', 'code': 'BOQH-2', 'status': 'approved',
                              'project_work_id': 'PW-1'}]},
        ])
        self.assertFalse(response.json()['data']['works'][0]['boq']['open'])

    def test_the_join_is_on_the_work_id_not_its_name(self):
        """Two works can share a name and only one of them owns the BOQ."""
        response, _get = self._get('CE2E-369-11', payloads=[
            {'project_works': [
                {'project_work_id': 'PW-1', 'project_work_name': 'Works'},
                {'project_work_id': 'PW-2', 'project_work_name': 'Works'},
            ]},
            {'boq_headers': [{'id': 'b', 'code': 'BOQH-1', 'status': 'draft',
                              'project_work_id': 'PW-2'}]},
        ])
        works = response.json()['data']['works']
        self.assertIsNone(works[0]['boq'])
        self.assertEqual(works[1]['boq']['code'], 'BOQH-1')

    # ── Failures that must not read as "you have none" ───────────────────

    def test_erp_being_down_is_503_not_an_empty_list(self):
        """An empty picker reads as "you have no projects", which is a
        different and wrong thing to tell somebody."""
        response, _get = self._get(
            error=ServiceUnavailable('down', service='erp'))
        self.assertEqual(response.status_code, 503)

    def test_an_unreadable_list_is_not_reported_as_none_either(self):
        response, _get = self._get(payloads={'unexpected': 'shape'})
        self.assertEqual(response.status_code, 502)

    def test_every_shape_erp_actually_uses_is_read(self):
        """ERP list endpoints come back as DRF pagination, as a named key, or
        as either wrapped in `data`. Reaching into the payload by hand matched
        none of the ones `fetch-boq-header` uses, and a perfectly good list
        read as "unreadable" — the picker offered nothing and the person could
        not import at all. `rows()` is where that knowledge lives."""
        row = {'project_code': 'CE2E-369-11', 'project_name': 'Purbachal'}
        for shape in ({'data': {'projects': [row]}},
                      {'projects': [row]},
                      {'results': [row]},
                      {'data': {'results': [row]}},
                      {'data': [row]}):
            with self.subTest(shape=list(shape)[0]):
                response, _get = self._get(payloads=shape)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    response.json()['data']['projects'][0]['code'],
                    'CE2E-369-11')

    def test_somebody_elses_extraction_is_404(self):
        theirs = BOQExtraction.objects.create(
            attachment=self.attachment, conversation=self.conversation,
            user_id=THEIR_ID, status=BOQExtraction.Status.REVIEW,
            company_id='erp-uuid-1',
        )
        with mock.patch('boq_ingest.views.erp.get') as get:
            response = self.client.get(
                self.url('extraction-targets', theirs.pk), **self.auth)
        self.assertEqual(response.status_code, 404)
        get.assert_not_called()


class WorkBreakdownIsMandatoryTests(ReviewAPITestCase):
    """No line reaches ERP without a work type and work breakdown.

    ERP's own check is deliberately off -- the field is optional there so old
    data can be migrated -- and the BOQ screen makes it mandatory instead. An
    import from a document used to send every row with none.
    """

    _commit = CommitTests._commit

    def test_rows_with_no_breakdown_are_refused_and_counted(self):
        response, post = self._commit(work_breakdown_code='')
        self.assertEqual(response.status_code, 400)
        body = response.json()
        # One row: the flagged one is left out of an import by default.
        self.assertEqual(body['missing_work_breakdown'], 1)
        self.assertIn('work breakdown', body['error'])
        post.assert_not_called()

    def test_the_apply_to_all_choice_goes_on_every_row(self):
        response, post = self._commit(work_breakdown_code='WB-012')
        self.assertEqual(response.status_code, 202)
        sent = post.call_args.kwargs['data']['rows']
        self.assertEqual({row['work_breakdown_code'] for row in sent}, {'WB-012'})

    def test_a_rows_own_choice_beats_the_apply_to_all(self):
        first, second = dict(CLEAN_ROW), dict(CLEAN_ROW)
        first['work_breakdown_code'] = 'WB-011'
        second['reference_to_client_BOQ'] = '9.99'
        response, post = self._commit(rows=[first, second],
                                      work_breakdown_code='WB-012')
        self.assertEqual(response.status_code, 202)
        sent = post.call_args.kwargs['data']['rows']
        self.assertEqual([row['work_breakdown_code'] for row in sent],
                         ['WB-011', 'WB-012'])

    def test_one_row_left_blank_blocks_the_whole_import(self):
        first, second = dict(CLEAN_ROW), dict(CLEAN_ROW)
        first['work_breakdown_code'] = 'WB-011'
        second['reference_to_client_BOQ'] = '9.99'
        response, post = self._commit(rows=[first, second], work_breakdown_code='')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['missing_work_breakdown'], 1)
        post.assert_not_called()


class WorkBreakdownListTests(ReviewAPITestCase):

    _get = TargetsTests._get

    def test_a_projects_work_breakdowns_come_with_its_works(self):
        response, get = self._get(project='CE2E-369-11', payloads=[
            {'project_works': [{'project_work_id': 'PW-1',
                                'project_work_name': 'Piling'}]},
            {'boq_headers': []},
        ])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['data']['work_breakdowns'], [
            {'code': 'WB-011', 'name': 'Piling', 'work_type': 'Civil'},
            {'code': 'WB-012', 'name': 'Brick work', 'work_type': 'Civil'},
        ])
        params = get.call_args_list[2].kwargs['params']
        self.assertEqual(params['work_breakdown'], 'true')
        self.assertEqual(params['project_code'], 'CE2E-369-11')
        self.assertEqual(params['company_id'], 'erp-uuid-1')
