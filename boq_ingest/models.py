"""What was read out of a document, and how far the reading got.

`Attachment.extracted_text` already exists and is the wrong place for this, for
three reasons worth stating because the tempting fix is to make it bigger:

* It is **flat text capped at 20,000 characters**, and it is injected verbatim
  into the prompt by `agent.context.attachment_context`. An 18-page BOQ would
  either be truncated into a half-document or would become the entire prompt.
* A BOQ is **rows**, not prose. The review table, the arithmetic gate and the
  bulk payload all need line items with a quantity and a rate in separate
  fields; re-parsing them out of text on every use is a second chance to get
  the same document wrong.
* Reading one takes **minutes and costs money**, so it has to survive a worker
  restart. Text has no notion of how far it got; this row does.

One row per attachment per attempt. The rows themselves live in `rows` rather
than in a child table, and that is deliberate: they are read and written as one
document, they are never queried across extractions, and a forty-row child
table per upload buys nothing but joins.
"""
import uuid

from django.db import models


class BOQExtraction(models.Model):
    """One attempt at reading one attached document."""

    class Status(models.TextChoices):
        PENDING = 'pending', 'Pending'
        READING = 'reading', 'Reading'
        # Read, checked, and waiting for a person to look at it. The deliberate
        # pause -- nothing reaches ERP until somebody says so.
        REVIEW = 'review', 'Awaiting review'
        IMPORTED = 'imported', 'Imported'
        FAILED = 'failed', 'Failed'
        CANCELLED = 'cancelled', 'Cancelled'

    class Kind(models.TextChoices):
        TEXT_PDF = 'text_pdf', 'PDF with text'
        SCANNED_PDF = 'scanned_pdf', 'Scanned PDF'
        DOCX = 'docx', 'Word document'
        XLSX = 'xlsx', 'Spreadsheet'
        UNSUPPORTED = 'unsupported', 'Unsupported'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    attachment = models.ForeignKey(
        'conversations.Attachment', on_delete=models.CASCADE,
        related_name='boq_extractions',
    )
    conversation = models.ForeignKey(
        'conversations.Conversation', on_delete=models.CASCADE,
        related_name='boq_extractions',
    )
    # A UUID, matching Conversation.user_id. HRM's user pk is a UUIDField and
    # `UUID(x) == str(x)` is False, so an ownership check against a string
    # would refuse the owner their own extraction.
    user_id = models.UUIDField(db_index=True)

    status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.PENDING,
    )
    kind = models.CharField(
        max_length=16, choices=Kind.choices, default=Kind.UNSUPPORTED,
    )

    pages_total = models.IntegerField(default=0)
    # Advanced per page, not per document. This is what makes a restart resume
    # rather than re-bill: every page of a scan is a paid vision call.
    pages_done = models.IntegerField(default=0)

    #: ``[{sl_no, item_code, description, unit, quantity, rate, amount,
    #:    bill_section, page, flag, flag_note, computed_amount}]``
    rows = models.JSONField(default=list, blank=True)
    #: The arithmetic verdict: line count, total, per-flag counts, and the
    #: comparison against any total the document stated for itself.
    totals = models.JSONField(default=dict, blank=True)
    #: Things a person should see before importing -- pages that failed, units
    #: that matched nothing, a grand total that does not tie out.
    warnings = models.JSONField(default=list, blank=True)

    #: Set once the rows have been handed to ERP, so the review screen can show
    #: the import's own progress and a second commit is refused.
    bulk_job_id = models.CharField(max_length=64, blank=True)

    #: ERP's own company UUID, resolved once when the read is started and kept
    #: here rather than re-derived at commit. The browser must not supply it:
    #: a company id is the whole of the scope check on the ERP side, and one
    #: arriving from a review screen would be a scope the user typed rather
    #: than one they hold. Blank on rows created before this field existed --
    #: commit resolves it again in that case.
    company_id = models.CharField(max_length=64, blank=True)

    error = models.TextField(blank=True)
    #: What the reading cost, for the operator rather than the user: pages
    #: rasterised and model calls made. A metered key makes this a real number.
    vision_calls = models.IntegerField(default=0)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['conversation', '-created_at'],
                         name='boq_extr_conv_created'),
            models.Index(fields=['user_id', 'status'], name='boq_extr_user_status'),
        ]

    def __str__(self):
        return f'{self.attachment_id} — {self.status} ({self.pages_done}/{self.pages_total})'

    @property
    def percent(self):
        if not self.pages_total:
            return 0
        return min(100, int(self.pages_done * 100 / self.pages_total))

    @property
    def is_open(self):
        """Is anyone still expected to do something about this?"""
        return self.status in (self.Status.PENDING, self.Status.READING,
                               self.Status.REVIEW)

    def touch(self, **fields):
        """Save named fields and nothing else.

        Progress is written from a worker while a browser polls, so a blind
        `save()` here would race the review screen's own writes and lose
        whichever landed first.
        """
        for key, value in fields.items():
            setattr(self, key, value)
        self.save(update_fields=[*fields, 'updated_at'])
