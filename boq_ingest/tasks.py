"""Reading a document off the request path.

`agent/tasks.py::run_agent_job` was reserved for exactly this and had never
been implemented; this is the job it was reserved for. It does not live there
because it needs the extraction model, and `agent` deliberately owns no tables.

The task is **idempotent and resumable**, which for a paid operation is not a
nicety: it is what stops a deploy during a read costing the price of the
document again. All the resumption logic is in `pipeline.run`, which picks up
from `pages_done`; this wrapper only has to avoid starting a second run of
something already finished.
"""
import logging

from celery import shared_task

from agent.ingestion import pipeline, tables
from agent.providers.base import ProviderError
from conversations.storage_utils import local_copy, suffix_for

from . import progress
from .models import BOQExtraction

logger = logging.getLogger('nexora_ai.agent')

#: A rate limit is the expected failure on a metered key, not an exceptional
#: one. Backing off and resuming is cheaper than abandoning a half-read
#: document, and `pages_done` means a retry costs only the pages still to do.
RETRY_DELAYS = (30, 120, 300)


@shared_task(
    name='boq_ingest.tasks.extract_document',
    bind=True,
    max_retries=len(RETRY_DELAYS),
    # The file is on disk and the row records progress, so nothing is lost by
    # a worker dying mid-page -- but the page being read when it died would be
    # paid for twice on an automatic re-delivery. Acknowledge late only for the
    # cheap paths; here the row is the safety net.
    acks_late=False,
)
def extract_document(self, extraction_id):
    try:
        extraction = BOQExtraction.objects.select_related('attachment').get(
            pk=extraction_id,
        )
    except BOQExtraction.DoesNotExist:
        logger.warning('Extraction %s no longer exists', extraction_id)
        return 'gone'

    if extraction.status in (BOQExtraction.Status.REVIEW,
                             BOQExtraction.Status.IMPORTED,
                             BOQExtraction.Status.CANCELLED):
        # Already done, or already answered. A duplicate delivery must not
        # re-read a document somebody has since approved.
        return extraction.status

    attachment = extraction.attachment

    def report(done, total, note):
        progress.publish(extraction.pk, done, total, note)

    try:
        # The readers take a path; on object storage that is a temporary copy.
        with local_copy(attachment.file, suffix=suffix_for(attachment)) as path:
            pipeline.run(
                extraction, path,
                attachment.content_type, attachment.original_name,
                progress=report,
            )
    except pipeline.DocumentTooLong as exc:
        extraction.touch(
            status=BOQExtraction.Status.FAILED,
            error=(
                f'That document is {exc.pages} pages, and the limit is '
                f'{exc.limit}. Split it and send the parts separately.'
            ),
        )
        progress.publish(extraction.pk, 0, exc.pages, extraction.error, 'failed')
        return 'too long'
    except tables.UnreadableDocument as exc:
        extraction.touch(status=BOQExtraction.Status.FAILED, error=str(exc))
        progress.publish(extraction.pk, 0, 0, str(exc), 'failed')
        return 'unreadable'
    except ProviderError as exc:
        # The model service, not the document. `pages_done` is already written,
        # so a retry resumes rather than restarting -- which is the whole point
        # of retrying a paid operation at all.
        delay = RETRY_DELAYS[min(self.request.retries, len(RETRY_DELAYS) - 1)]
        progress.publish(
            extraction.pk, extraction.pages_done, extraction.pages_total,
            'Waiting for the model service, then carrying on where it stopped.',
            'reading',
        )
        logger.warning('Extraction %s deferred: %s', extraction_id, exc)
        raise self.retry(exc=exc, countdown=delay)
    except Exception as exc:
        logger.exception('Extraction %s failed', extraction_id)
        extraction.touch(
            status=BOQExtraction.Status.FAILED,
            error=f'The document could not be read. ({exc})',
        )
        progress.publish(extraction.pk, 0, 0, 'The document could not be read.',
                         'failed')
        return 'failed'

    summary = extraction.totals or {}
    progress.publish(
        extraction.pk, extraction.pages_total, extraction.pages_total,
        f'Read {summary.get("line_count", 0)} line(s).', 'review',
    )
    logger.info(
        'Extraction %s read %s line(s) from %s page(s) in %s model call(s)',
        extraction_id, summary.get('line_count', 0),
        extraction.pages_total, extraction.vision_calls,
    )
    return 'review'
