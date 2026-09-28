"""Taking the user to what they just made.

A project, a work and a BOQ are all created from a card, and all three end
somewhere the user has never been: a detail page with the new record on it. The
panel is where the conversation happened, not where the work lives, so a
confirmed write ends with the browser following the record link -- which is the
"auto redirecting to pages" half of the two-phase write.

Everything below is about **not** doing it at the wrong moment, because a
redirect fired on the wrong turn is indistinguishable from the app losing the
user's place:

* nothing was written -- a decline, an expiry, a refusal;
* the flow is not finished -- there is another card on screen;
* the only link is to a list page the user was already looking at.

The href never comes from the model. It is built by :mod:`agent.links` from an
id ERP returned, and `record=True` is set there rather than sniffed out of the
URL here.
"""
from datetime import timedelta

from django.test import TestCase, override_settings
from django.utils import timezone

from agent import links
from agent.interactions import Interaction, Kind, Option
from agent.providers.base import LLMProvider, StreamChunk
from agent.runtime import AgentRuntime
from agent.tools.confirmed import Outcome
from agent.tools.results import ok, refused
from authentication.models import NexoraUser
from conversations.models import Conversation, Message, PendingInteraction

USER_ID = '9d7f1aab-8f1a-442a-b91e-291d1811f70a'


class Quiet(LLMProvider):
    name = 'quiet'

    def __init__(self, reply='Done.'):
        super().__init__(model='test')
        self.reply = reply

    async def stream_chat(self, messages, tools=None, **options):
        yield StreamChunk(type=StreamChunk.TEXT, text=self.reply)
        yield StreamChunk(type=StreamChunk.DONE)

    async def health(self):
        return {'ok': True}


class LinkMarkingTests(TestCase):
    """Which links are records, decided where the routes are known."""

    def test_a_created_record_is_marked_a_record(self):
        self.assertTrue(links.project('RVT-abc-1', 'erp-uuid-1')['record'])
        self.assertTrue(links.boq('boq-9', 'erp-uuid-1')['record'])
        self.assertTrue(links.budget('bud-9', 'erp-uuid-1')['record'])

    def test_a_list_page_is_not(self):
        for listing in (links.projects(), links.project_works(),
                        links.boq_list(), links.budget_list()):
            self.assertNotIn('record', listing)

    def test_leave_links_are_deliberately_not_records(self):
        """Applying for leave ends on the page the user was already on. The
        card beneath the reply is what they want next, not a page change."""
        self.assertNotIn('record', links.my_request('55'))

    def test_a_record_link_still_refuses_a_missing_company(self):
        """`record` must not become a way round the guarantee that a detail
        link carries the scope its page needs."""
        self.assertIsNone(links.boq('boq-9', None))


class JobLinkTests(TestCase):
    """A bulk import is a decision, and the link has to reach it.

    Every other write this assistant makes is finished when it returns. A bulk
    import is not: ERP takes the rows, checks them and stops, with nothing
    saved, waiting for a person. So the destination is the job — the page's
    bulk history modal opened on it, where the rows that will be created, the
    rows that will not and the confirm button all are — and not the BOQ or the
    budget itself, which at that moment still has nothing on it.
    """

    def test_the_job_id_travels_in_the_href(self):
        link = links.budget_job('bud-9', 'erp-uuid-1', 'job-77')
        self.assertEqual(
            link['href'],
            '/project-management/budget-management/budget-items/'
            'bud-9?company_id=erp-uuid-1&bulk_job=job-77',
        )
        self.assertTrue(link['record'])

    def test_the_boq_side_is_the_same_shape(self):
        link = links.boq_job('boq-9', 'erp-uuid-1', 'job-77')
        self.assertEqual(
            link['href'],
            '/project-management/boq-management/boq-items/'
            'boq-9?company_id=erp-uuid-1&bulk_job=job-77',
        )

    def test_no_job_id_means_no_link(self):
        """ERP answered without a job id, so there is nothing to open on.

        Falling back to the plain detail page would take the user to an empty
        BOQ and let them conclude the import had failed. `reference()` drops
        the link instead, and the reply's list link is what remains.
        """
        self.assertIsNone(links.budget_job('bud-9', 'erp-uuid-1', None))
        self.assertIsNone(links.boq_job('boq-9', 'erp-uuid-1', ''))

    def test_a_missing_company_still_drops_it(self):
        self.assertIsNone(links.budget_job('bud-9', None, 'job-77'))


class NavigateEventTests(TestCase):

    def setUp(self):
        self.user = NexoraUser({
            'user_id': USER_ID, 'username': 'TCL10095',
            'employee_id': 'TCL10095', 'company_reference_id': 4,
            'is_active': True,
        })
        self.conversation = Conversation.objects.create(
            user_id=USER_ID, company_reference_id=4,
        )
        self.row = PendingInteraction.objects.create(
            conversation=self.conversation,
            user_id=USER_ID,
            kind=Kind.FORM,
            payload={'kind': 'form', 'title': 'Create this project?',
                     'options': [{'id': 'create', 'label': 'Create project'}]},
            tool_name='create_project',
            arguments={'company_id': 'erp-uuid-1'},
            expires_at=timezone.now() + timedelta(minutes=30),
        )

    async def _events(self, outcome):
        runtime = AgentRuntime(
            conversation=self.conversation, user=self.user,
            user_token='jwt', provider=Quiet(),
        )
        return [event async for event in runtime.stream_outcome(outcome)]

    def _written(self, *references):
        result = ok('Project created.', references=references)
        result.mutating = True
        return result

    def _click(self, result, follow_on=None, status=None):
        return Outcome(status or PendingInteraction.Status.ANSWERED,
                       result=result, message='Project created.',
                       interaction=self.row, option_id='create',
                       follow_on=follow_on)

    async def test_a_created_project_is_opened(self):
        events = await self._events(self._click(self._written(
            links.project('RVT-abc-1', 'erp-uuid-1'), links.projects(),
        )))

        names = [e['event'] for e in events]
        self.assertIn('navigate', names)
        # After `done`, never before: the reply and the reference chip are on
        # screen before the page moves.
        self.assertGreater(names.index('navigate'), names.index('done'))

        data = next(e['data'] for e in events if e['event'] == 'navigate')
        self.assertEqual(
            data['href'],
            '/project-management/project/RVT-abc-1?company_id=erp-uuid-1',
        )
        self.assertTrue(data['href'].startswith('/'))
        self.assertGreater(data['delay_ms'], 0)

    async def test_a_list_link_alone_navigates_nowhere(self):
        events = await self._events(self._click(
            self._written(links.projects())))
        self.assertNotIn('navigate', [e['event'] for e in events])

    async def test_a_refused_write_navigates_nowhere(self):
        """Nothing was created, so there is nothing to open -- and being moved
        to a page after a failure reads as the failure having been imaginary."""
        failed = refused('It did not go through, and nothing was changed.')
        failed.mutating = True
        events = await self._events(self._click(failed))
        self.assertNotIn('navigate', [e['event'] for e in events])

    async def test_a_declined_card_navigates_nowhere(self):
        events = await self._events(self._click(
            None, status=PendingInteraction.Status.CANCELLED))
        self.assertNotIn('navigate', [e['event'] for e in events])

    async def test_an_unfinished_flow_navigates_nowhere(self):
        """A follow-on card is the next question. Navigating away from a
        question is how a flow gets abandoned half-done."""
        follow_on = Interaction(
            kind=Kind.CONFIRM, title='Add a work to it?',
            options=(Option('yes', 'Add a work'),),
            tool_name='create_project_work',
            arguments={'company_id': 'erp-uuid-1'},
        )
        events = await self._events(self._click(
            self._written(links.project('RVT-abc-1', 'erp-uuid-1')),
            follow_on=follow_on,
        ))
        self.assertNotIn('navigate', [e['event'] for e in events])

    @override_settings(NEXORA_AI_NAVIGATE_DELAY_MS=0)
    async def test_zero_delay_turns_the_redirect_off(self):
        """The operator's off switch, since a deployment may dislike being
        moved. The write still happens and the link is still shown."""
        events = await self._events(self._click(self._written(
            links.project('RVT-abc-1', 'erp-uuid-1'))))
        names = [e['event'] for e in events]
        self.assertNotIn('navigate', names)
        self.assertIn('references', names)


class IngestBlockFromAClickTests(TestCase):
    """The progress panel has to survive the confirmed-write path too.

    Reading a BOQ is the one flow whose tool runs *only* from a click: the
    preview counts the pages and asks first, because vision costs real money
    per page. So `import_boq_document` never goes through `AgentLoop.run`,
    where the `boq_ingest` event was originally emitted — and the first live
    run extracted 23 line items in Celery while the panel showed nothing at
    all. Four minutes of a blank reply is indistinguishable from a feature
    that does not work.
    """

    def setUp(self):
        self.user = NexoraUser({
            'user_id': USER_ID, 'username': 'TCL10095',
            'employee_id': 'TCL10095', 'company_reference_id': 4,
            'is_active': True,
        })
        self.conversation = Conversation.objects.create(
            user_id=USER_ID, company_reference_id=4,
        )
        self.row = PendingInteraction.objects.create(
            conversation=self.conversation, user_id=USER_ID, kind=Kind.CONFIRM,
            payload={'kind': 'confirm', 'title': 'Read this BOQ?',
                     'options': [{'id': 'read', 'label': 'Read it'}]},
            tool_name='import_boq_document',
            arguments={'attachment_id': 'a', 'company_id': 'erp-uuid-1'},
            expires_at=timezone.now() + timedelta(minutes=30),
        )

    async def _events(self, result):
        runtime = AgentRuntime(
            conversation=self.conversation, user=self.user,
            user_token='jwt', provider=Quiet(),
        )
        outcome = Outcome(PendingInteraction.Status.ANSWERED, result=result,
                          message='Reading it now.', interaction=self.row,
                          option_id='read')
        return [event async for event in runtime.stream_outcome(outcome)]

    async def test_a_started_read_puts_the_progress_panel_on_screen(self):
        started = ok('Reading it now.', data={
            'extraction_id': 'e1e2e3e4-0000-0000-0000-00000000abcd',
            'company_id': 'erp-uuid-1',
        })
        events = await self._events(started)

        block = next((e['data'] for e in events if e['event'] == 'boq_ingest'), None)
        self.assertIsNotNone(block)
        self.assertEqual(block['extraction_id'],
                         'e1e2e3e4-0000-0000-0000-00000000abcd')
        # The company has to travel with it: the review screen lists the BOQs
        # it could import into, and that list is company-scoped.
        self.assertEqual(block['company_id'], 'erp-uuid-1')

    async def test_it_is_stored_on_the_message_not_only_streamed(self):
        """A reopened thread must show the panel it showed live — the read
        outlives the connection that started it."""
        await self._events(ok('Reading it now.', data={
            'extraction_id': 'e1e2e3e4-0000-0000-0000-00000000abcd'}))

        row = await Message.objects.filter(
            conversation=self.conversation, role=Message.Role.ASSISTANT,
        ).order_by('-created_at').afirst()
        self.assertIn('boq_ingest', row.blocks or {})

    async def test_a_result_that_started_nothing_puts_no_panel_up(self):
        """A progress bar that will never move is worse than none."""
        events = await self._events(refused('That file could not be read.'))
        self.assertNotIn('boq_ingest', [e['event'] for e in events])


class IngestBlockSurvivesAReloadTests(TestCase):
    """The block is stored, not only streamed.

    A document read takes minutes and outlives the connection that started it.
    The first live run streamed the panel correctly and then lost it on the
    next reload — the thread came back with `findings` and no `boq_ingest`, so
    a person who closed the panel while it read had no way back to their own
    23 extracted rows.
    """

    def test_the_loop_stores_the_block_it_streams(self):
        from agent.loop import ingest_block

        started = ok('Reading it now.', data={
            'extraction_id': 'e1e2e3e4-0000-0000-0000-00000000abcd',
            'company_id': 'erp-uuid-1',
        })
        block = ingest_block(started)

        self.assertIsNotNone(block)
        self.assertEqual(block['extraction_id'],
                         'e1e2e3e4-0000-0000-0000-00000000abcd')

    def test_a_failed_start_produces_no_block_to_store(self):
        from agent.loop import ingest_block

        self.assertIsNone(ingest_block(refused('Could not be read.')))
        self.assertIsNone(ingest_block(ok('Done.', data={'nothing': 1})))
