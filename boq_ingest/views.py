"""The review screen's API: watch it read, look at what it found, import it.

Three endpoints and one rule between them: **the browser proposes, the server
decides.** Rows sent back from the review table are re-checked by the
arithmetic gate here, then re-validated by ERP's own bulk spec against the real
BOQ header and the real unit list, then paused again at VALIDATED. A person
editing a cell changes what is proposed; it does not change what is trusted.

Ownership is checked on every one of them, against `user_id` on the row rather
than against the conversation. They are the same person today, but the check
that matters is "is this yours", and reading it off the row is the version of
that check which stays correct if conversations are ever shared.
"""
import logging

from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from authentication.permissions import HasNexoraAIAccess
from service_gateway.client import ServiceError, ServiceUnavailable
from service_gateway.erp import erp

from agent.tools.catalog._erp_http import rows

from . import progress
from .models import BOQExtraction
from .serializers import (BOQExtractionDetailSerializer, CommitSerializer,
                          BOQExtractionStatusSerializer)

logger = logging.getLogger('nexora_ai.agent')


class _Unreadable(Exception):
    """An ERP list came back in a shape `rows()` does not know.

    Carries the word for what was being listed, so the sentence the user sees
    names it: "ERP returned a work list this could not read" is a bug report
    somebody can act on; "could not load" is not.
    """

ROWS_ENDPOINT = ('/api/project-management/boq-management/'
                 'boq-header-line-items/bulk/rows/json/')
HEADERS_ENDPOINT = ('/api/project-management/boq-management/boq-header/'
                    'fetch-boq-header/')
PROJECTS_ENDPOINT = '/api/project-management/projects/fetch-projects/'
UTILS_ENDPOINT = '/api/project-management/project-management-utils/project/utils/'
LINE_UTILS_ENDPOINT = ('/api/project-management/project-management-utils/'
                       'boq-header-line-items/utils/')
CREATE_HEADER_ENDPOINT = ('/api/project-management/boq-management/boq-header/'
                          'create-boq-header/')


class _OwnedExtractionView(APIView):
    permission_classes = [HasNexoraAIAccess]

    def extraction_or_404(self, request, pk):
        try:
            extraction = BOQExtraction.objects.select_related('attachment').get(pk=pk)
        except (BOQExtraction.DoesNotExist, ValueError):
            return None, Response(
                {'error': 'That document reading no longer exists.'},
                status=status.HTTP_404_NOT_FOUND,
            )
        if str(extraction.user_id) != str(request.user.id):
            # 404, not 403. Confirming that somebody else's extraction exists
            # is itself information about them.
            return None, Response(
                {'error': 'That document reading no longer exists.'},
                status=status.HTTP_404_NOT_FOUND,
            )
        return extraction, None


class BOQExtractionStatusView(_OwnedExtractionView):
    """Polled while it reads. Cheap on purpose -- no rows."""

    def get(self, request, pk):
        extraction, error = self.extraction_or_404(request, pk)
        if error:
            return error

        data = BOQExtractionStatusSerializer(extraction).data
        # The narration, when there is one. Redis may be empty and that is not
        # a failure: the row's own page counts still say where it is.
        live = progress.read(extraction.pk)
        if live:
            data['note'] = live.get('note', '')
        return Response({'data': data}, status=status.HTTP_200_OK)


class BOQExtractionDetailView(_OwnedExtractionView):
    """The review table."""

    def get(self, request, pk):
        extraction, error = self.extraction_or_404(request, pk)
        if error:
            return error
        return Response(
            {'data': BOQExtractionDetailSerializer(extraction).data},
            status=status.HTTP_200_OK,
        )

    def delete(self, request, pk):
        """Throw the reading away. What "No, don't import this" means."""
        extraction, error = self.extraction_or_404(request, pk)
        if error:
            return error
        if extraction.status == BOQExtraction.Status.IMPORTED:
            return Response(
                {'error': 'That BOQ has already been imported.'},
                status=status.HTTP_409_CONFLICT,
            )
        extraction.touch(status=BOQExtraction.Status.CANCELLED)
        progress.clear(extraction.pk)
        return Response(status=status.HTTP_204_NO_CONTENT)


class BOQExtractionTargetsView(_OwnedExtractionView):
    """Where these line items go: a project, then a **work** inside it.

    Not "which BOQ". Importing a BOQ document is the act that *creates* the
    BOQ, so asking the person to pick an existing one was asking them for the
    thing they came here to make -- and the list was empty for exactly the
    project they meant. `BOQHeader` is `unique_together ['project',
    'project_work']`, so the work they pick determines the BOQ completely:
    either it already has one and the rows join it, or it has none and one is
    created on the way.

    Which is the general rule for this domain, and the reason the two screens
    ask different questions:

    * **a BOQ is attached to a work** -- so importing a BOQ asks for the work;
    * **a budget is attached to a BOQ line** -- so budgeting asks for the BOQ.

    Two calls rather than one, because ERP's work list is per project and
    capped (`MetadataBuilder.add_project_works`, limit 20). It could not be
    fetched company-wide even if a flat list of every work in the company were
    usable, which past a dozen it is not.

    The list is ERP's, fetched with the caller's own token and scoped by the
    company id stored on the extraction when the read was started -- never one
    the browser supplies.
    """

    #: ERP's words for "still accepting line items". Anything else is shown
    #: disabled rather than hidden, so somebody looking for a BOQ they know
    #: exists is told why it cannot be used instead of wondering where it went.
    OPEN = {'draft', 'pending', 'revision'}

    def get(self, request, pk):
        extraction, error = self.extraction_or_404(request, pk)
        if error:
            return error

        if not extraction.company_id:
            return Response(
                {'error': 'This reading has no company on it, so its projects '
                          'cannot be listed. Start the read again.'},
                status=status.HTTP_409_CONFLICT,
            )

        project = (request.query_params.get('project') or '').strip()
        try:
            if project:
                return Response({'data': self._works(request, extraction, project)},
                                status=status.HTTP_200_OK)
            return Response({'data': self._projects(request, extraction)},
                            status=status.HTTP_200_OK)
        except ServiceUnavailable:
            return Response(
                {'error': 'ERP is not answering, so the list could not be '
                          'loaded. Try again shortly.'},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        except ServiceError as exc:
            return Response({'error': str(exc.message)},
                            status=status.HTTP_400_BAD_REQUEST)
        except _Unreadable as exc:
            logger.warning('Unreadable %s list for extraction %s', exc, pk)
            return Response(
                {'error': f'ERP returned a {exc} list this could not read.'},
                status=status.HTTP_502_BAD_GATEWAY,
            )

    def _get(self, request, endpoint, params):
        return erp.get(endpoint, params=params, user_token=request.user.token,
                       timeout=15, retries=0) or {}

    def _projects(self, request, extraction):
        params = {'company_id': extraction.company_id, 'page_size': 100}
        search = (request.query_params.get('q') or '').strip()
        if search:
            params['search'] = search

        found = rows(self._get(request, PROJECTS_ENDPOINT, params), 'projects')
        if found is None:
            raise _Unreadable('project')

        return {'projects': [
            {
                'code': str(row.get('project_code') or ''),
                'name': str(row.get('project_name')
                            or row.get('short_name')
                            or row.get('project_code') or ''),
            }
            for row in found
            if isinstance(row, dict) and row.get('project_code')
        ]}

    def _works(self, request, extraction, project):
        """One project's works, each carrying the BOQ it already has, if any."""
        works = rows(self._get(request, UTILS_ENDPOINT, {
            'company_id': extraction.company_id,
            'project_work': 'true',
            'project_code': project,
        }), 'project_works')
        if works is None:
            raise _Unreadable('work')

        headers = rows(self._get(request, HEADERS_ENDPOINT, {
            'company_id': extraction.company_id,
            'project_code': project,
            'page_size': 100,
        }), 'boq_headers', 'boq_header')
        if headers is None:
            raise _Unreadable('BOQ')

        # Joined on the work id rather than the work *name*: two works may be
        # named the same thing and only one of them owns the BOQ.
        by_work = {
            str(row.get('project_work_id')): row
            for row in headers
            if isinstance(row, dict) and row.get('project_work_id')
        }

        offered = []
        for row in works:
            if not isinstance(row, dict) or not row.get('project_work_id'):
                continue
            work_id = str(row['project_work_id'])
            header = by_work.get(work_id)
            offered.append({
                'id': work_id,
                'name': str(row.get('project_work_name') or work_id),
                'boq': {
                    'code': str(header.get('code') or ''),
                    'id': str(header.get('id') or ''),
                    'title': str(header.get('title') or ''),
                    'open': str(header.get('status') or '').lower() in self.OPEN,
                } if header else None,
            })
        return {'project': project, 'works': offered,
                'work_breakdowns': self._work_breakdowns(request, extraction, project)}

    #: `MetadataBuilder` pages its lists at twenty; this is two hundred.
    BREAKDOWN_PAGES = 10

    def _work_breakdowns(self, request, extraction, project):
        """The project's work breakdowns, each with the work type it is under.

        Every imported line needs one. ERP leaves it optional -- for data
        migration -- and the BOQ screen makes it mandatory, so a line imported
        from a document without one is a line that screen would never have
        saved. The review table asks for it per row; this is its list.

        An unreadable list is returned empty rather than failing the whole
        targets call: the works are still worth showing, and the commit will
        refuse rows with no breakdown either way.
        """
        collected = []
        for page in range(1, self.BREAKDOWN_PAGES + 1):
            params = {
                'company_id': extraction.company_id,
                'work_breakdown': 'true',
                'project_code': project,
            }
            if page > 1:
                params['work_breakdown_page'] = page
            try:
                payload = self._get(request, LINE_UTILS_ENDPOINT, params)
            except ServiceError:
                break
            envelope = payload.get('work_breakdown') if isinstance(payload, dict) else None
            found = rows(payload, 'work_breakdown')
            if not found:
                break
            collected.extend(row for row in found if isinstance(row, dict))
            total = envelope.get('count') if isinstance(envelope, dict) else None
            if not isinstance(total, int) or len(collected) >= total:
                break

        return [
            {
                'code': str(row.get('code') or ''),
                'name': str(row.get('name') or row.get('code') or ''),
                'work_type': str(row.get('work_type__work_type')
                                 or row.get('work_type_name') or ''),
            }
            for row in collected if row.get('code')
        ]


class BOQExtractionCommitView(_OwnedExtractionView):
    """Hand the approved rows to ERP.

    This does not write BOQ items. It starts an ERP bulk job, which validates
    every row and stops at VALIDATED -- the import itself is a further call
    that the bulk review screen makes. Two pauses rather than one, and the
    second belongs to ERP because ERP owns the data.
    """

    def post(self, request, pk):
        from agent.ingestion import arithmetic
        from agent.ingestion.mapping import to_erp_rows

        extraction, error = self.extraction_or_404(request, pk)
        if error:
            return error

        if extraction.status == BOQExtraction.Status.IMPORTED:
            return Response(
                {'error': 'These line items have already been sent to ERP.',
                 'bulk_job_id': extraction.bulk_job_id},
                status=status.HTTP_409_CONFLICT,
            )
        if extraction.status != BOQExtraction.Status.REVIEW:
            return Response(
                {'error': 'That document has not finished being read.'},
                status=status.HTTP_409_CONFLICT,
            )

        form = CommitSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        supplied = form.validated_data

        rows = supplied.get('rows') or extraction.rows or []
        if supplied.get('rows'):
            # Edited in the browser, so re-run the arithmetic gate over them.
            # A person correcting a rate must have the new figure checked the
            # same way the original was -- otherwise editing is a way round the
            # check that exists to protect them.
            rows = arithmetic.check_rows(rows)

        if not supplied.get('include_flagged'):
            rows = [row for row in rows if row.get('flag') in (arithmetic.OK,
                                                               arithmetic.NO_RATE)]
        if not rows:
            return Response(
                {'error': 'There are no line items to import. Every row still '
                          'has something that needs looking at.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not extraction.company_id:
            return Response(
                {'error': 'This reading has no company on it, so nothing can '
                          'be imported from it. Start the read again.'},
                status=status.HTTP_409_CONFLICT,
            )

        header, problem = self._header_for(request, extraction, supplied)
        if problem:
            return problem

        # Work type and work breakdown are mandatory on a BOQ line. ERP does
        # not enforce it (the field is optional there for data migration), so
        # it is enforced here, on the rows actually being sent.
        fallback = (supplied.get('work_breakdown_code') or '').strip()
        missing = 0
        for row in rows:
            code = str(row.get('work_breakdown_code') or '').strip() or fallback
            if code:
                row['work_breakdown_code'] = code
            else:
                missing += 1
        if missing:
            return Response(
                {'error': f'{missing} line item(s) have no work type and work '
                          f'breakdown chosen. Every BOQ line needs one before '
                          f'it can be imported.',
                 'missing_work_breakdown': missing},
                status=status.HTTP_400_BAD_REQUEST,
            )

        payload = {
            'spec': 'boq-item',
            # The company stored when the read was started, never one the
            # browser sent. On the ERP side the company id *is* the scope
            # check, so accepting it from a review screen would let a person
            # import into a company by typing its id rather than by holding it.
            'company_id': extraction.company_id,
            'rows': to_erp_rows(rows, header['code']),
        }

        try:
            answer = erp.post(
                ROWS_ENDPOINT, data=payload,
                user_token=request.user.token,
                timeout=30, retries=0,
            ) or {}
        except ServiceUnavailable:
            return Response(
                {'error': 'ERP is not answering, so nothing was imported. '
                          'Try again shortly.'},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        except ServiceError as exc:
            # ERP refusing is ERP working correctly and telling us we asked
            # wrongly. Its own words are more useful than ours.
            return Response({'error': str(exc.message)},
                            status=status.HTTP_400_BAD_REQUEST)

        job = (answer.get('data') or {})
        job_id = str(job.get('id') or '')
        extraction.touch(
            status=BOQExtraction.Status.IMPORTED,
            bulk_job_id=job_id,
        )
        progress.clear(extraction.pk)

        return Response(
            {
                'message': f'{len(rows)} line item(s) sent to ERP for checking.',
                'data': {'bulk_job_id': job_id, 'row_count': len(rows),
                         'job': job, 'boq': header},
            },
            status=status.HTTP_202_ACCEPTED,
        )

    def _header_for(self, request, extraction, supplied):
        """The BOQ these rows join: the work's own, or a new one. Or a refusal.

        The work is what the person chose, and `unique_together ['project',
        'project_work']` makes it decisive -- there is at most one BOQ it could
        mean. Looking it up here rather than trusting a code from the browser
        keeps the same rule the rest of this module follows: the browser
        proposes, the server decides. A browser that sent a BOQ code belonging
        to another project would otherwise have chosen where the rows land.
        """
        project = supplied['project_code']
        work_id = supplied['project_work_id']

        try:
            headers = rows(erp.get(
                HEADERS_ENDPOINT,
                params={'company_id': extraction.company_id,
                        'project_code': project,
                        'project_work_id': work_id,
                        'page_size': 5},
                user_token=request.user.token, timeout=15, retries=0,
            ) or {}, 'boq_headers', 'boq_header')
        except ServiceUnavailable:
            return None, Response(
                {'error': 'ERP is not answering, so nothing was imported. '
                          'Try again shortly.'},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        except ServiceError as exc:
            return None, Response({'error': str(exc.message)},
                                  status=status.HTTP_400_BAD_REQUEST)

        if headers is None:
            return None, Response(
                {'error': 'ERP returned a BOQ list this could not read, so '
                          'nothing was imported.'},
                status=status.HTTP_502_BAD_GATEWAY,
            )

        existing = next((row for row in headers
                         if isinstance(row, dict) and row.get('code')), None)
        if existing:
            state = str(existing.get('status') or '').lower()
            if state not in BOQExtractionTargetsView.OPEN:
                # ERP would refuse the rows anyway; refusing here says which
                # BOQ and why, which its per-row errors would not.
                return None, Response(
                    {'error': f"That work's BOQ ({existing.get('code')}) is "
                              f"{state or 'not open'}, so line items cannot be "
                              f"added to it."},
                    status=status.HTTP_409_CONFLICT,
                )
            return {'code': str(existing['code']),
                    'id': str(existing.get('id') or ''),
                    'title': str(existing.get('title') or ''),
                    'created': False}, None

        # No BOQ on that work, so this import creates it. That is the normal
        # case for a BOQ document -- the document *is* the BOQ -- and the
        # panel says so before the button is pressed.
        title = (supplied.get('boq_title') or '').strip()[:120]
        try:
            answer = erp.post(
                CREATE_HEADER_ENDPOINT,
                data={'project': project,
                      'project_work': work_id,
                      'title': title or 'BOQ'},
                user_token=request.user.token, timeout=25, retries=0,
            ) or {}
        except ServiceUnavailable:
            return None, Response(
                {'error': 'ERP is not answering, so the BOQ could not be '
                          'created and nothing was imported.'},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        except ServiceError as exc:
            return None, Response({'error': str(exc.message)},
                                  status=status.HTTP_400_BAD_REQUEST)

        made = answer.get('data') if isinstance(answer.get('data'), dict) else answer
        code = str((made or {}).get('code') or '')
        if not code:
            return None, Response(
                {'error': 'ERP created no BOQ for that work, so nothing was '
                          'imported. Try again shortly.'},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        return {'code': code,
                'id': str((made or {}).get('id') or ''),
                'title': str((made or {}).get('title') or title),
                'created': True}, None
