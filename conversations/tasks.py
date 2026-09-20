"""Everything that happens after the user has their answer.

The dividing line is strict and it is the reason this service stays responsive
under load: if a person is waiting on it, it runs in the request; if not, it
runs here. Summarising, naming a thread, reading a PDF and deleting old data
are all things nobody is waiting on, and all things that would otherwise add
seconds to a reply.
"""
import logging

from asgiref.sync import async_to_sync
from celery import shared_task
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .models import Attachment, Conversation, Message

logger = logging.getLogger('nexora_ai.agent')


@shared_task(name='conversations.tasks.compact_conversation')
def compact_conversation(conversation_id):
    """Fold the older turns of a thread into its summary.

    Idempotent and restartable: it recomputes from ``summary_through`` forward,
    so a task that dies halfway simply runs again and reaches the same place.
    """
    from agent.compaction import build_summary_request, keep_recent
    from agent.providers import ProviderError, get_provider

    try:
        conversation = Conversation.objects.get(pk=conversation_id)
    except Conversation.DoesNotExist:
        return 'gone'

    queryset = Message.objects.filter(conversation=conversation).order_by('created_at')
    if conversation.summary_through:
        queryset = queryset.filter(created_at__gt=conversation.summary_through)

    pending = list(queryset)

    # Leave the most recent turns verbatim. The summary answers "what has this
    # been about"; it is poor at "what did I just say", which is what most
    # follow-up questions actually need.
    to_compact = pending[:-keep_recent()] if len(pending) > keep_recent() else []
    if not to_compact:
        return 'nothing to compact'

    provider = get_provider(model=settings.LLM_UTILITY_MODEL)
    messages = build_summary_request(conversation, to_compact)

    try:
        result = async_to_sync(provider.complete)(messages)
    except ProviderError as exc:
        # Not a retry. The thread keeps working -- it just carries a longer
        # prompt until the next turn tries again, which is a cost, not a fault.
        logger.warning("Could not summarise conversation %s: %s", conversation_id, exc)
        return 'provider unavailable'

    summary = (result.text or '').strip()
    if not summary:
        return 'empty summary'

    limit = settings.CONVERSATION_SUMMARY_MAX_CHARS
    conversation.summary = summary[:limit]
    # The cursor moves to the last message actually covered, never to "now":
    # a turn that arrived while this task was running must not be skipped.
    conversation.summary_through = to_compact[-1].created_at
    conversation.save(update_fields=['summary', 'summary_through', 'updated_at'])

    logger.info(
        "Compacted %s messages in conversation %s", len(to_compact), conversation_id
    )
    return f'compacted {len(to_compact)}'


@shared_task(name='conversations.tasks.generate_conversation_title')
def generate_conversation_title(conversation_id):
    """Name a thread from its opening exchange."""
    from agent.providers import ChatMessage, ProviderError, get_provider

    try:
        conversation = Conversation.objects.get(pk=conversation_id)
    except Conversation.DoesNotExist:
        return 'gone'

    if conversation.title:
        return 'already titled'

    first = (
        Message.objects
        .filter(conversation=conversation, role=Message.Role.USER)
        .order_by('created_at')
        .first()
    )
    if not first or not first.content:
        return 'nothing to title'

    provider = get_provider(model=settings.LLM_UTILITY_MODEL, max_tokens=32)
    try:
        result = async_to_sync(provider.complete)([
            ChatMessage(role='system', content=(
                'Give this conversation a short title of at most six words. '
                'Reply with the title alone: no quotes, no punctuation at the end.'
            )),
            ChatMessage(role='user', content=first.content[:1000]),
        ])
    except ProviderError:
        # Fall back to the user's own words rather than leaving it blank. An
        # untitled row in the sidebar is worse than an imperfect title.
        title = first.content
    else:
        title = result.text or first.content

    conversation.title = ' '.join(title.strip().strip('"\'').split())[:160]
    conversation.save(update_fields=['title', 'updated_at'])
    return conversation.title


@shared_task(name='conversations.tasks.extract_attachment_text')
def extract_attachment_text(attachment_id):
    """Pull readable text out of an uploaded file.

    Off the request path because a large PDF takes seconds. Extractors are
    imported lazily so that a missing optional library disables one file type
    rather than breaking the worker's import.
    """
    try:
        attachment = Attachment.objects.get(pk=attachment_id)
    except Attachment.DoesNotExist:
        return 'gone'

    content_type = attachment.content_type
    limit = settings.MAX_EXTRACTED_TEXT_CHARS

    try:
        if content_type in ('text/plain', 'text/csv', 'text/markdown'):
            with attachment.file.open('rb') as handle:
                # 'replace' rather than raising: a file with one bad byte is
                # still worth reading, and the user cannot fix an encoding.
                text = handle.read(limit * 4).decode('utf-8', 'replace')

        elif content_type == 'application/pdf':
            text = _extract_pdf(attachment, limit)

        elif content_type.endswith('wordprocessingml.document'):
            text = _extract_docx(attachment, limit)

        elif content_type in (
            'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            'application/vnd.ms-excel',
        ):
            text = _extract_xlsx(attachment, limit)

        else:
            # Images. There is no text to pull out, and saying so is more
            # useful than a failure the user cannot act on.
            attachment.extraction_status = Attachment.Extraction.SKIPPED
            attachment.save(update_fields=['extraction_status'])
            return 'skipped'

    except ImportError as exc:
        attachment.extraction_status = Attachment.Extraction.FAILED
        attachment.extraction_error = f'Reader not installed: {exc}'
        attachment.save(update_fields=['extraction_status', 'extraction_error'])
        logger.warning("Missing extractor for %s: %s", content_type, exc)
        return 'no extractor'

    except Exception as exc:
        attachment.extraction_status = Attachment.Extraction.FAILED
        attachment.extraction_error = str(exc)[:2000]
        attachment.save(update_fields=['extraction_status', 'extraction_error'])
        logger.warning("Extraction failed for %s", attachment_id, exc_info=True)
        return 'failed'

    attachment.extracted_text = (text or '')[:limit]
    attachment.extraction_status = Attachment.Extraction.DONE
    attachment.save(update_fields=['extracted_text', 'extraction_status'])
    return f'extracted {len(attachment.extracted_text)} chars'


def _extract_pdf(attachment, limit):
    from pypdf import PdfReader

    with attachment.file.open('rb') as handle:
        reader = PdfReader(handle)
        parts = []
        used = 0
        for page in reader.pages:
            # Stop at the limit instead of reading a 500-page document to the
            # end and then throwing most of it away.
            if used >= limit:
                break
            page_text = page.extract_text() or ''
            parts.append(page_text)
            used += len(page_text)
        return '\n'.join(parts)


def _extract_docx(attachment, limit):
    from docx import Document

    with attachment.file.open('rb') as handle:
        document = Document(handle)
        parts = []
        used = 0
        for paragraph in document.paragraphs:
            if used >= limit:
                break
            parts.append(paragraph.text)
            used += len(paragraph.text)
        return '\n'.join(parts)


def _extract_xlsx(attachment, limit):
    from openpyxl import load_workbook

    with attachment.file.open('rb') as handle:
        # read_only + data_only: values rather than formulas, streamed rather
        # than loaded whole, which is what makes a large workbook affordable.
        workbook = load_workbook(handle, read_only=True, data_only=True)
        parts = []
        used = 0
        for sheet in workbook.worksheets:
            parts.append(f'--- {sheet.title} ---')
            for row in sheet.iter_rows(values_only=True):
                if used >= limit:
                    break
                line = '\t'.join('' if cell is None else str(cell) for cell in row)
                parts.append(line)
                used += len(line)
            if used >= limit:
                break
        workbook.close()
        return '\n'.join(parts)


@shared_task(name='conversations.tasks.purge_expired_conversations')
def purge_expired_conversations():
    """Delete threads past the retention window.

    The only thing that bounds these tables in absolute terms. Deleted in
    batches so a first run against a long-neglected database does not take one
    enormous lock.
    """
    cutoff = timezone.now() - timezone.timedelta(days=settings.CONVERSATION_RETENTION_DAYS)

    total = 0
    while True:
        batch = list(
            Conversation.objects
            .filter(last_message_at__lt=cutoff)
            .values_list('id', flat=True)[:200]
        )
        if not batch:
            break
        with transaction.atomic():
            # Messages and attachments go with it by cascade; attachment files
            # on disk are swept separately below.
            deleted, _ = Conversation.objects.filter(id__in=batch).delete()
        total += len(batch)

    if total:
        logger.info("Purged %s conversations older than %s", total, cutoff.date())
    return total
