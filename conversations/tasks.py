"""Everything that happens after the user has their answer.

The dividing line is strict and it is the reason this service stays responsive
under load: if a person is waiting on it, it runs in the request; if not, it
runs here. Summarising, naming a thread, reading a PDF, looking up who the
caller is and deleting old data are all things nobody is waiting on, and all
things that would otherwise add seconds to a reply.
"""
import logging

from asgiref.sync import async_to_sync
from celery import shared_task
from django.conf import settings
from django.db import transaction
from django.db.models import Count
from django.utils import timezone

from . import legacy_office
from .models import Attachment, Conversation, Message
from .storage_utils import local_copy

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
    """Name a thread from its opening exchange.

    Refuses to touch a thread the person has renamed themselves. That check is
    on ``title_source`` and not merely on "is the title empty", because the two
    disagree in the case that matters: someone renames a thread, the model
    later produces a better name for it, and the background task quietly
    overwrites what they chose.
    """
    from agent.providers import ChatMessage, ProviderError, get_provider

    try:
        conversation = Conversation.objects.get(pk=conversation_id)
    except Conversation.DoesNotExist:
        return 'gone'

    if conversation.title_source == Conversation.TitleSource.USER:
        return 'named by the user'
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
            ChatMessage(role='system', content=TITLE_PROMPT),
            ChatMessage(role='user', content=first.content[:1000]),
        ])
    except ProviderError:
        # Fall back to the user's own words rather than leaving it blank. An
        # untitled row in the sidebar is worse than an imperfect title.
        title = ''
    else:
        title = result.text or ''

    title = clean_title(title) or clean_title(first.content, words=8)
    if not title:
        return 'nothing to title'

    # Written under a filter rather than a plain save: the person may have
    # renamed the thread in the seconds this task spent waiting on a model, and
    # the last writer must be them, not this.
    updated = (
        Conversation.objects
        .filter(pk=conversation.pk, title_source=Conversation.TitleSource.AUTO, title='')
        .update(title=title, updated_at=timezone.now())
    )
    if not updated:
        return 'renamed while titling'
    return title


TITLE_PROMPT = (
    'Give this conversation a short title of at most six words. '
    'Reply with the title alone: no quotes, no punctuation at the end.'
)


def clean_title(text, words=None):
    """A single tidy line fit for the sidebar.

    Used on both the model's answer and the fallback to the user's own first
    message, so a model that replies with a paragraph and a model that is down
    produce the same *shape* of label rather than one neat title and one wall
    of text spilling out of the list.
    """
    if not text:
        return ''
    # First line only: a chatty small model likes to add "Here is a title:".
    line = text.strip().splitlines()[0] if text.strip() else ''
    line = ' '.join(line.split()).strip('"\'` ').rstrip('.,:;!-')
    if words:
        parts = line.split(' ')
        if len(parts) > words:
            line = ' '.join(parts[:words]) + '...'
    return line[:160]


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
    # The stored bound, not the prompt's: see MAX_STORED_ATTACHMENT_CHARS.
    limit = getattr(settings, 'MAX_STORED_ATTACHMENT_CHARS',
                    settings.MAX_EXTRACTED_TEXT_CHARS)

    try:
        if content_type in ('text/plain', 'text/csv', 'text/markdown'):
            with attachment.file.open('rb') as handle:
                # 'replace' rather than raising: a file with one bad byte is
                # still worth reading, and the user cannot fix an encoding.
                raw = handle.read(limit * 4)
                encoding = 'utf-16' if raw[:2] in (b'\xff\xfe', b'\xfe\xff') else 'utf-8'
                text = raw.decode(encoding, 'replace')

        elif content_type == 'application/pdf':
            text = _extract_pdf(attachment, limit)
            if _is_scan(text):
                # No text layer: a scan, or a photo saved as PDF. pypdf returns
                # a few stray characters and the file used to be recorded as
                # read -- and then left out of the prompt for having nothing in
                # it, so the assistant told the person who had just uploaded it
                # that no PDF had come through.
                text = _transcribe_pdf(attachment, limit) or text

        elif content_type.endswith('wordprocessingml.document'):
            text = _extract_docx(attachment, limit)

        elif content_type.endswith('spreadsheetml.sheet'):
            text = _extract_xlsx(attachment, limit)

        elif content_type in _LEGACY_READERS:
            # Office 97-2003. Read by walking the file's own records; nothing
            # in it is run -- see `conversations.legacy_office`.
            with attachment.file.open('rb') as handle:
                text = _LEGACY_READERS[content_type](handle, limit)

        elif content_type.endswith('presentationml.presentation'):
            text = _extract_pptx(attachment, limit)

        elif content_type.startswith('image/') and _vision_enabled():
            # A photo of a document is a document. Read by the vision model,
            # the same way a scanned PDF page is.
            text = _transcribe_image(attachment, limit)

        else:
            # Nothing here can read it, and saying so is more useful than a
            # failure the user cannot act on.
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


#: Below this many characters a PDF is treated as having no text layer. The
#: scans seen in practice extract to 2-5 characters of noise.
SCAN_TEXT_FLOOR = 40

TRANSCRIBE_SYSTEM = (
    "You transcribe documents. Write out all the text on the page exactly as "
    "it appears, top to bottom. Keep each table row on one line with its "
    "cells separated by ' | '. Do not summarise, explain, translate or add "
    "anything that is not on the page. If the page has no readable text, "
    "reply with a one-line description of what it shows."
)


def _vision_enabled():
    return getattr(settings, 'NEXORA_AI_ATTACHMENT_VISION', 'on') == 'on'


def _is_scan(text):
    return len((text or '').strip()) < SCAN_TEXT_FLOOR


def _transcribe(image_bytes, mime='image/png'):
    """One page image as text, via the vision model."""
    import base64

    from asgiref.sync import async_to_sync

    from agent.ingestion.extractor import _vision_provider
    from agent.providers import ChatMessage

    encoded = base64.b64encode(image_bytes).decode('ascii')
    chunk = async_to_sync(_vision_provider().complete)([
        ChatMessage(role='system', content=TRANSCRIBE_SYSTEM),
        ChatMessage(role='user', content=[
            {'type': 'text', 'text': 'Transcribe this page.'},
            {'type': 'image_url',
             'image_url': {'url': f'data:{mime};base64,{encoded}', 'detail': 'high'}},
        ]),
    ])
    return (chunk.text or '').strip()


def _transcribe_pdf(attachment, limit):
    """A scanned PDF's first pages as text. ``''`` when it cannot be done.

    Bounded by ``NEXORA_AI_ATTACHMENT_VISION_PAGES``: every page is a paid
    image read, and somebody asking "explain this PDF" in chat has not agreed
    to the cost of a forty-page one. A long document says where it stopped.
    """
    if not _vision_enabled():
        return ''

    from agent.ingestion import tables

    max_pages = int(getattr(settings, 'NEXORA_AI_ATTACHMENT_VISION_PAGES', 6))
    dpi = int(getattr(settings, 'NEXORA_AI_ATTACHMENT_VISION_DPI', 150))

    try:
        from pypdf import PdfReader
        with attachment.file.open('rb') as handle:
            total = len(PdfReader(handle).pages)
    except Exception:
        total = max_pages

    parts, used = [], 0
    # pdftoppm needs a path; on object storage that is a temporary copy.
    with local_copy(attachment.file, suffix='.pdf') as pdf_path:
        for page in range(1, min(total, max_pages) + 1):
            if used >= limit:
                break
            for image in tables.rasterise(pdf_path, first=page, last=page, dpi=dpi):
                text = _transcribe(image)
                parts.append(f'[Page {page}]\n{text}')
                used += len(text)
    if total > max_pages:
        parts.append(
            f'[Only the first {max_pages} of {total} pages were read. The rest '
            f'of this document has not been read.]'
        )
    return '\n\n'.join(parts)


def _transcribe_image(attachment, limit):
    with attachment.file.open('rb') as handle:
        data = handle.read()
    return _transcribe(data, mime=attachment.content_type or 'image/png')[:limit]


def ensure_extracted(attachment):
    """Make sure ``attachment`` has been read, now, and return it refreshed.

    The upload queues extraction on a worker and the user can press send
    before the worker has started -- or while no worker is consuming the queue
    at all, which is how five of ten development uploads were left ``pending``
    for good. A message is about to be answered *from* this file, so a file
    still pending is read here, in this thread, rather than left out.

    Safe alongside the worker: both write the same text to the same row.
    """
    if (attachment.extraction_status != Attachment.Extraction.PENDING
            and not _cut_at_the_old_bound(attachment)):
        return attachment
    try:
        extract_attachment_text.run(str(attachment.pk))
    except Exception:
        logger.warning("Inline extraction failed for %s", attachment.pk, exc_info=True)
    attachment.refresh_from_db()
    return attachment


def _cut_at_the_old_bound(attachment):
    """Was this file's text cut where the prompt's limit used to cut it?

    Stored text was once bounded by ``MAX_EXTRACTED_TEXT_CHARS`` -- what one
    prompt holds -- so a long document kept only its opening, and a question
    about its last page was answered "it does not say". Such a row is exactly
    that many characters long, and so is anything read by a worker still
    running the old code. Read again, it gets the whole text.
    """
    old_bound = settings.MAX_EXTRACTED_TEXT_CHARS
    stored = getattr(settings, 'MAX_STORED_ATTACHMENT_CHARS', old_bound)
    return (stored > old_bound
            and attachment.extraction_status == Attachment.Extraction.DONE
            and len(attachment.extracted_text or '') == old_bound)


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


_LEGACY_READERS = {
    legacy_office.DOC: legacy_office.doc_text,
    legacy_office.XLS: legacy_office.xls_text,
    legacy_office.PPT: legacy_office.ppt_text,
}


def _extract_pptx(attachment, limit):
    """The text on each slide, in slide order.

    Read straight out of the container with a pattern rather than an XML
    parser: all that is wanted is the text runs, and not parsing the markup
    means there are no entities to expand and nothing to resolve. Each slide
    is read up to a bound, so a part that unpacks to far more than it claims
    cannot take the worker's memory with it.
    """
    import re
    import zipfile
    from html import unescape

    slide = re.compile(r'ppt/slides/slide(\d+)\.xml$')
    run = re.compile(rb'<a:t(?:\s[^>]*)?>(.*?)</a:t>', re.S)
    per_slide = 4 * 1024 * 1024

    parts, used = [], 0
    with attachment.file.open('rb') as handle, zipfile.ZipFile(handle) as deck:
        slides = sorted(
            (int(match.group(1)), name)
            for name in deck.namelist() if (match := slide.search(name))
        )
        for number, name in slides:
            if used >= limit:
                break
            with deck.open(name) as part:
                markup = part.read(per_slide)
            lines = [unescape(text.decode('utf-8', 'replace')) for text in run.findall(markup)]
            body = '\n'.join(line for line in lines if line.strip())
            parts.append(f'--- Slide {number} ---\n{body}')
            used += len(body)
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


DELETE_BATCH_SIZE = 200


def delete_conversations(conversation_ids):
    """Delete conversations and the files that belong to them.

    The rows go by cascade -- messages, attachments, runs. The uploaded *files*
    do not: a ``FileField`` row disappearing leaves its bytes on disk forever,
    and retention that frees rows while the attachment directory grows without
    bound is retention that does not work. So the files are unlinked first,
    inside the same call, rather than left to a sweeper nobody wrote.

    Deleted in batches so a first run against a long-neglected database does
    not take one enormous lock.
    """
    total = 0
    ids = list(conversation_ids)

    for start in range(0, len(ids), DELETE_BATCH_SIZE):
        batch = ids[start:start + DELETE_BATCH_SIZE]

        # Before the rows go, so there is still something to ask where the
        # bytes are. A file that is already gone is not an error -- storage and
        # database can disagree after a restore.
        for attachment in Attachment.objects.filter(conversation_id__in=batch):
            try:
                attachment.file.delete(save=False)
            except Exception:
                logger.warning(
                    "Could not remove the file for attachment %s", attachment.id,
                    exc_info=True,
                )

        with transaction.atomic():
            Conversation.objects.filter(id__in=batch).delete()
        total += len(batch)

    return total


@shared_task(name='conversations.tasks.purge_expired_conversations')
def purge_expired_conversations():
    """Delete threads past the absolute retention window.

    The only thing that bounds these tables regardless of who is using them.
    Its companion below bounds one person's history instead; this one does not
    care whose thread it is.
    """
    cutoff = timezone.now() - timezone.timedelta(days=settings.CONVERSATION_RETENTION_DAYS)

    total = 0
    while True:
        batch = list(
            Conversation.objects
            .filter(last_message_at__lt=cutoff)
            .values_list('id', flat=True)[:DELETE_BATCH_SIZE]
        )
        if not batch:
            break
        total += delete_conversations(batch)

    if total:
        logger.info("Purged %s conversations older than %s", total, cutoff.date())
    return total


@shared_task(name='conversations.tasks.purge_idle_conversations_over_cap')
def purge_idle_conversations_over_cap():
    """Trim any one person's history back to the cap, oldest idle threads first.

    Two conditions, and *both* must hold before a thread is deleted:

    * its owner is over ``CONVERSATION_MAX_PER_USER`` threads, and
    * it has been idle for ``CONVERSATION_IDLE_DAYS``.

    Neither alone is enough, and the reason is what makes this safe to run
    every night. Age alone would delete a two-month-old thread from someone who
    has nine, which is a thread they still open. Count alone would delete
    someone's thread from this morning because they had a busy week. Together
    they say the only thing worth saying: *you have far more of these than a
    sidebar can show, and these particular ones you stopped using long ago.*

    "Idle" is ``last_message_at``, which only a real turn moves -- not
    ``updated_at``, which a rename or an archive touches. Renaming a thread
    does not rescue it from deletion, and it should not: the question is
    whether the conversation is still being *used*.

    Only the surplus goes. A person at 140 threads with 130 of them idle loses
    40 and keeps 100 -- the newest 100, whatever their age.
    """
    cap = getattr(settings, 'CONVERSATION_MAX_PER_USER', 100)
    idle_days = getattr(settings, 'CONVERSATION_IDLE_DAYS', 60)
    if cap <= 0:
        return 0

    cutoff = timezone.now() - timezone.timedelta(days=idle_days)

    # One grouped pass to find the few users this can possibly apply to,
    # instead of a per-user count over everybody. ``order_by()`` clears the
    # model's default ordering, which would otherwise join ``last_message_at``
    # into the GROUP BY and return one row per conversation.
    crowded = (
        Conversation.objects
        .values('user_id')
        .annotate(total=Count('id'))
        .filter(total__gt=cap)
        .order_by()
    )

    total = 0
    for row in crowded:
        surplus = row['total'] - cap

        # Oldest-idle first, and never more than the surplus: the slice is what
        # keeps the newest ``cap`` threads no matter how old they are.
        doomed = list(
            Conversation.objects
            .filter(user_id=row['user_id'], last_message_at__lt=cutoff)
            .order_by('last_message_at')
            .values_list('id', flat=True)[:surplus]
        )
        if not doomed:
            continue

        deleted = delete_conversations(doomed)
        total += deleted
        logger.info(
            "Trimmed %s idle conversations for user %s (%s over the cap of %s)",
            deleted, row['user_id'], surplus, cap,
        )

    return total


@shared_task(name='conversations.tasks.warm_user_profile')
def warm_user_profile(user_id, token_handle):
    """Fetch and cache who someone is, before they ask anything.

    Queued when the panel is opened, which is the one moment in this feature
    where there is time to spare: the person still has to read the sidebar and
    type. By the time their first message arrives the profile is a cache hit,
    and the generation never waits on HRM.

    The token arrives as a vault handle, never as the JWT itself -- task
    arguments go into the broker and the result backend, and a bearer
    credential does not belong in either.
    """
    from authentication.models import NexoraUser
    from authentication.profile_client import profile_for
    from authentication.token_vault import resolve

    token = resolve(token_handle)
    if not token:
        # The handle expired, or the person logged out. Nothing to warm with,
        # and the next real request will fetch it inline.
        return 'no token'

    user = NexoraUser({'user_id': user_id, 'username': '', '_token': token})
    return 'warmed' if profile_for(user, user_token=token) else 'nothing to cache'
