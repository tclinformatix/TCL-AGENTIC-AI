"""Reading a BOQ out of an attached document and importing it.

The longest flow in the catalogue, and it is three separate consents rather
than one, because it spends two different things that a person should be asked
about separately:

1. **The model call asks to read.** Reading an 18-page scan is eighteen vision
   calls against a metered key, so the preview counts the pages *without*
   reading them and puts the number on a card. Nothing is spent until a click.
2. **Reading produces a review, not an import.** The rows land in a
   `BOQExtraction` and the person is shown them, with anything that failed the
   arithmetic check marked. Still nothing in ERP.
3. **Importing is a separate click**, and it goes through ERP's own bulk
   engine -- which validates every row again, against the real BOQ header and
   the real unit list, and pauses a second time at VALIDATED before anything
   is written.

That is three chances to stop and one for the assistant to be wrong in a way
somebody notices. It is also why this tool's `handler` does something unusual:
it starts a background job rather than performing the write. The write is the
*third* step, and it is reached from the review screen, not from here.
"""
import logging

from django.utils import timezone

from conversations.storage_utils import local_copy, suffix_for

from agent import links
from agent.interactions import (ON_SCREEN, Fact, Interaction, Kind, Option,
                                Stage, Variant)

from ...registry import Confirm, Scope, ToolSpec, register_tool
from ...results import invalid, ok, proposed, unavailable
from ._scope import CompanyAmbiguous, CompanyUnavailable, company_problem, resolve_company

logger = logging.getLogger('nexora_ai.agent')


def _attachments_for(context):
    """The files on the message that triggered this turn, newest first.

    A BOQ import is always about a document the person just sent, so the tool
    never asks the model *which* file -- it reads the conversation's own most
    recent attachments. A model naming a file is a model that can name the
    wrong one.
    """
    from conversations.models import Attachment

    return list(
        Attachment.objects
        .filter(conversation_id=context.conversation_id)
        .order_by('-created_at')[:5]
    )


def import_boq_preview(arguments, context):
    """Count what reading would cost, and ask."""
    from agent.ingestion import pipeline, tables
    from boq_ingest.models import BOQExtraction

    attachments = _attachments_for(context)
    if not attachments:
        return invalid(
            "There is no document attached to this conversation. Ask the user "
            "to attach the BOQ file — a PDF, a Word .docx or an Excel .xlsx — "
            "and say that a spreadsheet reads most accurately."
        )

    attachment = attachments[0]

    try:
        company_id = resolve_company(context, arguments.get('company'))
    except (CompanyUnavailable, CompanyAmbiguous) as exc:
        return company_problem(exc)

    # Already read? Then this is somebody asking again, and re-reading would
    # charge them twice for an answer that is already on screen.
    existing = BOQExtraction.objects.filter(
        attachment=attachment,
        status__in=(BOQExtraction.Status.REVIEW, BOQExtraction.Status.READING),
    ).first()
    if existing:
        summary = existing.totals or {}
        if existing.status == BOQExtraction.Status.REVIEW:
            return ok(
                f'"{attachment.original_name}" has already been read: '
                f'{summary.get("line_count", 0)} line item(s), '
                f'{summary.get("needs_review", 0)} needing a look. The review '
                f'table is on screen.',
                note='Tell them it is ready to review. Do not offer to read it '
                     'again.',
                data={'extraction_id': str(existing.pk),
                      'company_id': existing.company_id or company_id},
            )
        return ok(
            f'"{attachment.original_name}" is being read now — page '
            f'{existing.pages_done} of {existing.pages_total}.',
            note='Tell them it is still going and the table will appear when '
                 'it is done.',
            data={'extraction_id': str(existing.pk),
                  'company_id': existing.company_id or company_id},
        )

    try:
        # The readers take a path; on object storage that is a temporary copy.
        with local_copy(attachment.file, suffix=suffix_for(attachment)) as path:
            info = pipeline.inspect(path, attachment.content_type,
                                    attachment.original_name)
    except tables.UnreadableDocument as exc:
        return invalid(
            f'That file could not be opened. {exc}',
            note='Tell the user exactly this, and suggest sending the BOQ as '
                 'an Excel file if they have one.',
        )
    except Exception:
        logger.warning('Could not inspect attachment %s', attachment.pk, exc_info=True)
        return unavailable(
            'That file could not be opened, so it has not been read. Tell the '
            'user to try attaching it again.'
        )

    if info['kind'] == 'unsupported':
        return invalid(info['message'], note='Tell the user exactly this.')

    if info.get('over_limit'):
        return invalid(
            f'That document is {info["pages"]} pages and the limit is '
            f'{info["limit"]}. Tell the user to split it and send the parts '
            f'separately.'
        )

    facts = [
        Fact('File', attachment.original_name),
        Fact('Pages', str(info['pages']), emphasis=True),
    ]
    warnings = []
    if info['billable']:
        # The honest version of the cost, in the unit the person controls.
        # Hiding this would make the first surprise a bill.
        facts.append(Fact('How it will be read',
                          'Scanned — every page goes to the vision model'))
        warnings.append(
            f'This is a scan, so reading it means {info["pages"]} model calls. '
            f'If you have the BOQ as a spreadsheet, that reads exactly and '
            f'costs nothing.'
        )
    else:
        facts.append(Fact('How it will be read', info['message']))

    card = Interaction(
        kind=Kind.CONFIRM,
        title='Read this BOQ?',
        summary=f'{attachment.original_name} — {info["pages"]} page(s)',
        facts=tuple(facts),
        warnings=tuple(warnings),
        options=(Option('read', 'Read it', Variant.PRIMARY),),
        arguments={
            'attachment_id': str(attachment.pk),
            'company_id': company_id,
        },
    )

    return proposed(
        "Nothing has been read yet and nothing has been imported. " + ON_SCREEN
        + " Do NOT say you have read the document or describe what is in it.",
        card,
        data=info,
    )


def import_boq_document(arguments, context):
    """Start the read. Reached only from a confirmed card.

    Returns as soon as the job is queued rather than waiting for it: an 18-page
    scan takes minutes and a tool call is bounded at 25 seconds. What the user
    sees next is the progress panel, which polls the extraction row.
    """
    from boq_ingest.models import BOQExtraction
    from boq_ingest.tasks import extract_document
    from conversations.models import Attachment

    attachment_id = arguments.get('attachment_id')
    try:
        attachment = Attachment.objects.get(
            pk=attachment_id, conversation_id=context.conversation_id,
        )
    except (Attachment.DoesNotExist, ValueError, TypeError):
        return invalid('That attachment is no longer available.')

    extraction = BOQExtraction.objects.create(
        attachment=attachment,
        conversation_id=context.conversation_id,
        user_id=context.user.id,
        status=BOQExtraction.Status.PENDING,
        # Resolved on the card, not at commit. By the time the review screen
        # is on show the turn that knew which company this was is long over,
        # and a company id arriving from a browser is a scope the user typed.
        company_id=str(arguments.get('company_id') or ''),
    )

    try:
        extract_document.delay(str(extraction.pk))
    except Exception:
        # A queued job that was never queued is the worst of both: the row says
        # pending forever and nobody is told. Say so now instead.
        logger.exception('Could not queue extraction %s', extraction.pk)
        extraction.touch(
            status=BOQExtraction.Status.FAILED,
            error='The reader could not be started.',
        )
        return unavailable(
            'The document reader could not be started, so nothing has been '
            'read. Tell the user to try again shortly.'
        )

    return ok(
        f'Reading "{attachment.original_name}" now. The line items will appear '
        f'for you to check before anything is created.',
        note='Say only that it has started and they will be shown the lines to '
             'check. Do NOT say anything has been imported or created.',
        data={'extraction_id': str(extraction.pk),
              'company_id': extraction.company_id},
    )


register_tool(ToolSpec(
    name='import_boq_document',
    description=(
        "Read a BOQ out of a document the user attached — a PDF (including a "
        "scan), a Word .docx or an Excel .xlsx — and prepare its line items "
        "for import. Use this ONLY when the user asks to import, load or set "
        "up a BOQ from a file. An attached file is not a request to import "
        "it: for a question about a document -- including one about a BOQ "
        "document, such as its total or what an item costs -- answer from the "
        "file's text instead.\n\n"
        "This does NOT import anything. It counts the pages and asks the user "
        "to confirm, then reads the document and shows them the line items to "
        "check. On that screen they pick the project and the WORK the lines "
        "belong to, and the BOQ is created for that work if it has none — a "
        "BOQ document is what creates a BOQ. So do NOT ask them which BOQ, and "
        "do NOT offer to create one first; the screen does both. Never say a "
        "BOQ has been created or imported."
    ),
    summary='Read a BOQ from an attached document (you check it before anything is created)',
    service='erp',
    parameters={
        'type': 'object',
        'properties': {
            'company': {
                'type': 'string',
                'description': (
                    'Which company, by name. Only needed if the user works in '
                    'more than one and has said which.'
                ),
            },
        },
        'required': [],
    },
    handler=import_boq_document,
    preview=import_boq_preview,
    requires=(('boq-items', 'bulk-upload-json'), ('boq-items', 'create')),
    scope=Scope.COMPANY,
    mutating=True,
    confirm=Confirm.ALWAYS,
    reads_documents=True,
    # Words about BOQs and importing, not words about files: "this pdf" and
    # "read the attached" describe every document anybody sends.
    triggers=('boq', 'import', 'upload', 'bill', 'quantities'),
    phrases=('read this boq', 'import the boq', 'import this boq',
             'bill of quantity', 'boq document', 'set this up as a boq',
             'upload the boq', 'upload this boq'),
))
