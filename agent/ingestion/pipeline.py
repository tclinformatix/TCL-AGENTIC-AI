"""Reading a whole document, one resumable page at a time.

Runs in Celery, because a tool call is bounded at 12-25 seconds and an 18-page
scan takes minutes. The shape is dictated by one fact: **every page of a scan
is a paid model call**, so the pipeline is built so that nothing is ever paid
for twice.

* Pages are processed in order and `pages_done` is committed after each one. A
  worker restart, a deploy, or a rate limit that outlasts its retries resumes
  at the next page rather than at the beginning.
* A page that fails is recorded as a warning and skipped. One unreadable page
  must not cost the other seventeen.
* The page count is known before any page is read, so the cost can be put in
  front of a person *before* it is incurred -- which is what the confirmation
  card in the tool does with it.

A spreadsheet never reaches a model at all. `tables.read_xlsx` already has the
cells; sending them to be transcribed would cost money to make an exact answer
approximate.
"""
import logging

from django.conf import settings

from agent.providers.base import ProviderError

from . import arithmetic, extractor, tables
from .mapping import map_rows

logger = logging.getLogger('nexora_ai.agent')


class DocumentTooLong(Exception):
    """More pages than the page cap allows. Carries the count for the message."""

    def __init__(self, pages, limit):
        self.pages = pages
        self.limit = limit
        super().__init__(f'{pages} pages, limit {limit}')


def inspect(path, content_type, filename):
    """What this document is and what reading it would cost, without reading it.

    Called before anything is spent, so a person can be shown "18 pages" and
    decide. Cheap: opening a PDF and counting pages does not rasterise them.
    """
    kind = tables.classify(content_type, filename)

    if kind == 'unsupported':
        return {
            'kind': 'unsupported',
            'pages': 0,
            'billable': False,
            'message': tables.unsupported_message(filename),
        }

    if kind == 'xlsx':
        sheets = tables.read_xlsx(path)
        return {
            'kind': 'xlsx',
            'pages': len(sheets),
            'billable': False,
            'message': f'A spreadsheet with {len(sheets)} sheet(s). Reading it '
                       f'is exact and costs nothing.',
        }

    if kind == 'docx':
        found = tables.read_docx_tables(path)
        return {
            'kind': 'docx',
            'pages': len(found),
            'billable': False,
            'message': f'A Word document with {len(found)} table(s).',
        }

    pages, scanned = tables.read_pdf_pages(path)
    limit = int(getattr(settings, 'NEXORA_AI_MAX_INGEST_PAGES', 60))
    return {
        'kind': 'scanned_pdf' if scanned else 'text_pdf',
        'pages': len(pages),
        'billable': scanned,
        'over_limit': len(pages) > limit,
        'limit': limit,
        'message': (
            f'A scanned PDF of {len(pages)} page(s). Each page has to be read '
            f'by the vision model.'
            if scanned else
            f'A PDF of {len(pages)} page(s) with readable text.'
        ),
    }


def run(extraction, path, content_type, filename, progress=None):
    """Read the document into ``extraction``. Resumes from ``pages_done``.

    ``progress(done, total, note)`` is called after each page so the caller can
    publish something for a browser to poll. It must never raise -- a reporting
    failure is not a reason to abandon a document that is being paid for.
    """
    kind = tables.classify(content_type, filename)

    if kind == 'unsupported':
        raise tables.UnreadableDocument(tables.unsupported_message(filename))

    if kind == 'xlsx':
        return _from_sheets(extraction, tables.read_xlsx(path), progress)
    if kind == 'docx':
        return _from_sheets(extraction, tables.read_docx_tables(path), progress)
    return _from_pdf(extraction, path, progress)


def _report(progress, done, total, note=''):
    if progress is None:
        return
    try:
        progress(done, total, note)
    except Exception:
        logger.warning('Ingestion progress callback failed', exc_info=True)


# ---------------------------------------------------------------------------
# Spreadsheets and Word tables — no model involved
# ---------------------------------------------------------------------------

def _from_sheets(extraction, sheets, progress):
    from .columns import rows_from_table

    rows = []
    warnings = []
    total = len(sheets)

    extraction.touch(pages_total=total, status=extraction.Status.READING)

    for index, sheet in enumerate(sheets, start=1):
        found, note = rows_from_table(sheet['rows'], sheet['title'])
        if note:
            warnings.append(note)
        for row in found:
            row.setdefault('bill_section', sheet['title'])
            row.setdefault('page', index)
        rows.extend(found)
        extraction.touch(pages_done=index)
        _report(progress, index, total,
                f'Read {sheet["title"]}: {len(found)} line(s).')

    return _finish(extraction, rows, warnings, stated_total=None)


# ---------------------------------------------------------------------------
# PDF
# ---------------------------------------------------------------------------

def _from_pdf(extraction, path, progress):
    pages, scanned = tables.read_pdf_pages(path)
    limit = int(getattr(settings, 'NEXORA_AI_MAX_INGEST_PAGES', 60))
    if len(pages) > limit:
        raise DocumentTooLong(len(pages), limit)

    total = len(pages)
    extraction.touch(
        pages_total=total,
        status=extraction.Status.READING,
        kind=(extraction.Kind.SCANNED_PDF if scanned else extraction.Kind.TEXT_PDF),
    )

    rows = list(extraction.rows or [])
    warnings = list(extraction.warnings or [])
    stated_total = (extraction.totals or {}).get('stated_total')
    section = None
    # Resume. `pages_done` is the count already paid for; a restart picks up
    # after it rather than re-reading the document from page one.
    start = max(0, int(extraction.pages_done or 0))
    if start:
        logger.info('Resuming extraction %s at page %s of %s',
                    extraction.pk, start + 1, total)
        for row in reversed(rows):
            if row.get('bill_section'):
                section = row['bill_section']
                break

    provider = extractor._vision_provider()
    calls = int(extraction.vision_calls or 0)

    for index in range(start, total):
        page = pages[index]
        number = page['page']
        try:
            if scanned:
                images = tables.rasterise(path, first=number, last=number)
                result = extractor.read_image_page(
                    images[0], number, total, section, provider=provider,
                )
                calls += 1
            else:
                result = extractor.read_text_page(
                    page['text'], number, total, section, provider=provider,
                )
                calls += 1
        except ProviderError as exc:
            # Not skipped. A rate limit or an outage is about the service, not
            # about this page, and carrying on would burn the rest of the
            # document against the same wall. Stopping leaves `pages_done`
            # where it is, so a retry resumes exactly here.
            logger.warning('Extraction %s stopped at page %s: %s',
                           extraction.pk, number, exc)
            extraction.touch(rows=rows, warnings=warnings, vision_calls=calls)
            raise
        except Exception as exc:
            warnings.append(f'Page {number} could not be read: {exc}')
            extraction.touch(pages_done=index + 1, warnings=warnings,
                             vision_calls=calls)
            _report(progress, index + 1, total, f'Page {number} could not be read.')
            continue

        section = result['section'] or section
        stated_total = result['stated_total'] or stated_total
        rows.extend(result['rows'])
        for note in result['unclear']:
            warnings.append(f'Page {number}: {note}')

        extraction.touch(pages_done=index + 1, rows=rows, warnings=warnings,
                         vision_calls=calls)
        _report(progress, index + 1, total,
                f'Page {number} of {total}: {len(result["rows"])} line(s).')

    return _finish(extraction, rows, warnings, stated_total)


# ---------------------------------------------------------------------------

def _finish(extraction, rows, warnings, stated_total):
    """Check the arithmetic, map to ERP rows, and pause for a person."""
    checked = arithmetic.check_rows(rows)
    summary = arithmetic.summarise(checked)

    verdict = arithmetic.check_against_stated_total(checked, stated_total)
    if verdict:
        summary['stated_total'] = verdict['stated']
        summary['stated_total_flag'] = verdict['flag']
        if verdict['note']:
            warnings.append(verdict['note'])

    mapped, mapping_warnings = map_rows(checked)
    warnings.extend(mapping_warnings)

    extraction.touch(
        rows=mapped,
        totals=summary,
        warnings=warnings,
        # REVIEW, not IMPORTED. Nothing has reached ERP: the rows sit here
        # until a person has looked at them and said so. That pause is the
        # whole safety property of this feature.
        status=extraction.Status.REVIEW,
    )
    return extraction
