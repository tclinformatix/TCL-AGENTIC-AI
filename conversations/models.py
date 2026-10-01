"""What Nexora AI stores.

Only three kinds of thing live in this database: conversations (what was said),
the bookkeeping of the runs that produced them, and the questions the assistant
has asked but not yet had answered. No user, no employee, no company record --
those belong to HRM, and a copy here would be a second source of truth that is
wrong the moment someone is transferred.

That third kind is newer than the rest and carries the most weight per row: a
``PendingInteraction`` is what stands between a model saying "shall I apply your
leave?" and a leave request existing. Read its docstring before changing it.

Ownership is therefore recorded as ``user_id``: HRM's user id, copied at
creation and never resolved to a name locally. Usernames change, ids do not,
and every access check in this service compares on the id.

That id is a **UUID** -- HRM's ``User`` model has
``id = models.UUIDField(primary_key=True)``. The company and location
references beside it are plain integers, because those models use Django's
default auto pk. The three are not interchangeable and the asymmetry is easy
to get wrong from reading HRM's view alone, which just says ``user.id``.

On growth, which is the whole design problem here. A chat table grows without
bound -- one row per turn, several per turn once tool calls are stored -- and a
naive version throttles the database twice over: once by writing constantly,
once by reading ever-longer histories to build ever-longer prompts.

Four things prevent that, and each is load-bearing:

*Writes are per turn, not per token.* A streaming reply is accumulated in
memory and written once when it completes (see :mod:`agent.runtime`). A row
per token would be thousands of UPDATEs for one answer.

*Reads are indexed for the only two queries that exist.* The sidebar wants one
user's threads newest-first; the thread view wants one conversation's messages
in order. The composite indexes below serve exactly those, so neither is ever
a sort over a growing table.

*Old turns are compacted, not re-read.* Past ``CONVERSATION_COMPACT_AFTER_MESSAGES``
turns, a background task folds the older ones into ``Conversation.summary`` and
moves ``summary_through`` forward. The prompt then carries that summary plus the
most recent turns, so prompt cost stops growing with thread length while the
model still knows what the conversation has been about. Nothing is deleted:
every original message stays readable, so the person scrolling back sees their
real history, not the summary.

*Whole threads expire.* Two rules, and they answer different questions.
``conversations.tasks.purge_expired_conversations`` deletes anything past the
absolute retention window, which is what bounds the table no matter who is
using it. ``conversations.tasks.purge_idle_conversations_over_cap`` bounds one
*person's* history instead: past a per-user cap, their oldest idle threads go
first. Someone who starts a thread a day would otherwise accumulate a sidebar
nobody can find anything in, months before the absolute window touches any of
it.

Sessions resume from this without any extra machinery: a conversation is the
session. Reopening the panel loads the most recent active thread and its
messages; starting a new one creates a row. Nothing is held in a server-side
session, so a resumed conversation works from another device and survives a
restart.
"""
import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone


class Conversation(models.Model):
    """One chat thread between a person and Nexora AI."""

    class Status(models.TextChoices):
        ACTIVE = 'active', 'Active'
        ARCHIVED = 'archived', 'Archived'

    class TitleSource(models.TextChoices):
        AUTO = 'auto', 'Generated'
        USER = 'user', 'Renamed by the user'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    # HRM's user id -- a UUID, not an integer. Not a foreign key, and there is
    # nothing here for it to point at.
    user_id = models.UUIDField(db_index=True)

    # The company the owner belonged to when the conversation started. Stamped
    # rather than looked up, so that transferring someone between companies
    # does not retroactively move their history into the new company's scope.
    #
    # An integer, unlike user_id above: HRM's Company uses the default auto pk.
    company_reference_id = models.BigIntegerField(null=True, blank=True, db_index=True)

    title = models.CharField(max_length=160, blank=True)

    # Who named it. The auto-namer reads this and stops: a thread the person
    # took the trouble to rename must not be renamed back by a background task
    # the next time it is titled, which is the sort of bug that looks like the
    # product forgetting what you told it. Blanking the title through the API
    # sets this back to AUTO, so "reset the name" is expressible without a
    # second endpoint.
    title_source = models.CharField(
        max_length=8, choices=TitleSource.choices, default=TitleSource.AUTO
    )

    status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.ACTIVE, db_index=True
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    # Distinct from ``updated_at``, which any write touches. The sidebar orders
    # by real activity, so it needs a column that only a message moves.
    last_message_at = models.DateTimeField(default=timezone.now, db_index=True)

    # --- rolling compaction ---------------------------------------------
    # A prose summary of everything up to ``summary_through``, written by
    # ``conversations.tasks.compact_conversation``. The model is given this
    # plus the recent turns, so a hundred-turn thread costs about the same to
    # answer as a ten-turn one.
    summary = models.TextField(blank=True)

    # How far the summary covers. A timestamp rather than a message id: a
    # deleted or edited message cannot leave it dangling, and the "messages
    # after this point" query is the same index the thread view already uses.
    summary_through = models.DateTimeField(null=True, blank=True)

    # Denormalised because the sidebar shows it and the compaction trigger
    # reads it on every completed turn. A COUNT(*) per conversation per turn is
    # exactly the kind of query that is free at ten users and not at a thousand.
    message_count = models.IntegerField(default=0)

    class Meta:
        ordering = ['-last_message_at']
        indexes = [
            # The sidebar query, exactly: this user's active threads, newest
            # first. Composite and ordered so it can be walked rather than
            # sorted.
            models.Index(
                fields=['user_id', 'status', '-last_message_at'],
                name='conv_user_status_recent',
            ),
            # The retention sweep, exactly: how many threads does this person
            # have, and which of them have been idle longest. The index above
            # cannot serve it -- ``status`` sits between the two columns it
            # needs, so the rows for one user are grouped by status before they
            # are ordered by age, and retention does not care about status.
            # With this one, counting every user's threads is an index-only
            # scan and picking the oldest is a walk from one end.
            models.Index(
                fields=['user_id', 'last_message_at'],
                name='conv_user_idle',
            ),
        ]

    def __str__(self):
        return self.title or f'Conversation {self.id}'

    def touch(self, when=None, messages_added=0):
        """Mark activity without rewriting the whole row.

        The counter is incremented with an F() expression rather than
        ``+= 1``: two turns completing at once would otherwise each write the
        value they read, and one of them would be lost.
        """
        self.last_message_at = when or timezone.now()
        fields = ['last_message_at', 'updated_at']
        if messages_added:
            self.message_count = models.F('message_count') + messages_added
            fields.append('message_count')
        self.save(update_fields=fields)
        if messages_added:
            self.refresh_from_db(fields=['message_count'])

    @property
    def uncompacted_count(self):
        """Roughly how many turns are not yet covered by the summary."""
        queryset = self.messages.all()
        if self.summary_through:
            queryset = queryset.filter(created_at__gt=self.summary_through)
        return queryset.count()


class Message(models.Model):
    """One turn. A user's question, an assistant's reply, or a tool's result."""

    class Role(models.TextChoices):
        USER = 'user', 'User'
        ASSISTANT = 'assistant', 'Assistant'
        TOOL = 'tool', 'Tool'
        SYSTEM = 'system', 'System'

    class Status(models.TextChoices):
        # An assistant message exists before its text does: the row is created
        # when generation starts so the stream has something to attach to, and
        # the browser has something to show while tokens arrive.
        PENDING = 'pending', 'Pending'
        STREAMING = 'streaming', 'Streaming'
        COMPLETE = 'complete', 'Complete'
        FAILED = 'failed', 'Failed'
        # The user navigated away or pressed stop. The partial text is kept:
        # half an answer is still worth reading, and silently discarding it
        # loses work the model has already been paid for.
        CANCELLED = 'cancelled', 'Cancelled'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    conversation = models.ForeignKey(
        Conversation, on_delete=models.CASCADE, related_name='messages'
    )

    role = models.CharField(max_length=16, choices=Role.choices)
    content = models.TextField(blank=True)
    status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.COMPLETE
    )

    tool_calls = models.JSONField(null=True, blank=True)
    tool_call_id = models.CharField(max_length=64, blank=True)

    # Everything in this turn that is not prose: the reference links it earned
    # and the id of any card it raised. Kept so that reopening a thread
    # re-renders what the user saw, rather than a bubble whose text says
    # "confirm below" with nothing below it.
    #
    # Separate from ``tool_calls`` and ``grounding`` because those are a record
    # of what happened, read by the compaction task and by whoever is debugging
    # a bad turn. This is presentation, read by the browser on every thread
    # load, and merging the two would ship the grounding ledger to the client.
    blocks = models.JSONField(null=True, blank=True)

    # What the turn actually did, beside what it said: which tools were offered,
    # which ran, what each returned, and any sentence the grounding gate
    # suppressed before it reached the user (see agent/grounding.py).
    #
    # Stored rather than only logged, because the suppression count is a
    # product metric, not a debugging aid. It answers "how often does the
    # configured model try to claim an action it did not take", which is how
    # you learn that a model is too small for the job -- from a query, before a
    # user learns it from a fabricated leave application.
    grounding = models.JSONField(null=True, blank=True)

    # What produced this, for cost accounting and for telling apart answers
    # from different models after a provider switch.
    provider = models.CharField(max_length=32, blank=True)
    model = models.CharField(max_length=120, blank=True)
    prompt_tokens = models.IntegerField(null=True, blank=True)
    completion_tokens = models.IntegerField(null=True, blank=True)
    latency_ms = models.IntegerField(null=True, blank=True)

    error = models.TextField(blank=True)

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['created_at']
        indexes = [
            # Reading one thread in order. The only query this table serves on
            # the request path.
            models.Index(fields=['conversation', 'created_at'], name='msg_conv_created'),
        ]

    def __str__(self):
        return f'{self.role}: {self.content[:60]}'


def attachment_upload_path(instance, filename):
    """Files are filed under their owner and conversation.

    Never under the name the browser supplied: that is attacker-controlled
    text, and letting it choose a path is how an upload ends up somewhere it
    was not meant to be. The original is preserved in ``original_name`` for
    display.
    """
    return f'attachments/{instance.uploaded_by_id}/{instance.conversation_id}/{instance.id}'


class Attachment(models.Model):
    """A file a person attached to a message."""

    class Extraction(models.TextChoices):
        PENDING = 'pending', 'Pending'
        DONE = 'done', 'Done'
        FAILED = 'failed', 'Failed'
        # Images and anything else with no text to pull out.
        SKIPPED = 'skipped', 'Skipped'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    conversation = models.ForeignKey(
        Conversation, on_delete=models.CASCADE, related_name='attachments'
    )
    # Null until the message it belongs to is sent, so a file can be uploaded
    # while the user is still typing.
    message = models.ForeignKey(
        Message, on_delete=models.CASCADE, related_name='attachments',
        null=True, blank=True,
    )

    # A UUID, matching Conversation.user_id.
    uploaded_by_id = models.UUIDField(db_index=True)

    # max_length raised from Django's default 100: the path below is
    # "attachments/<uuid>/<uuid>/<uuid>", which is 122 characters. At the
    # default, Django silently truncates the stem and appends a random suffix
    # to make it fit -- the file still saves, but under a mangled name that no
    # longer matches its row's id.
    file = models.FileField(upload_to=attachment_upload_path, max_length=255)
    original_name = models.CharField(max_length=255)
    content_type = models.CharField(max_length=120)
    size_bytes = models.BigIntegerField()
    checksum = models.CharField(max_length=64, blank=True)

    # Text pulled out of the file by a Celery task, capped at
    # MAX_EXTRACTED_TEXT_CHARS. Extraction is off the request path because a
    # large PDF takes seconds, and nobody should watch a spinner for it.
    extracted_text = models.TextField(blank=True)
    extraction_status = models.CharField(
        max_length=16, choices=Extraction.choices, default=Extraction.PENDING
    )
    extraction_error = models.TextField(blank=True)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at']
        indexes = [
            models.Index(fields=['conversation', 'created_at'], name='att_conv_created'),
        ]

    def __str__(self):
        return self.original_name


class PendingInteraction(models.Model):
    """A question the assistant asked, and privately, what answering it does.

    The row exists because a click has to be able to cause a write without the
    browser being able to say *what* write. So it is split down the middle:

    * ``payload`` is what the user was shown, and it is the only half the
      browser ever receives.
    * ``tool_name`` and ``arguments`` are what runs, and they never leave this
      process. They are the executor's cleaned, scope-applied arguments --
      already checked against the caller's permissions and narrowed to the
      locations they may see -- captured at the moment the card was built.

    A response therefore names an option id and some declared field values, and
    that is the entire vocabulary available to it. There is no way to express
    "run this other tool", "for this other employee", or "with these other
    dates", because the wire format has no slot for any of them. An attacker
    holding a valid session can choose a different button of the ones they were
    offered; that is the whole of the attack surface, and it is the same thing
    they could do by looking at the screen and clicking.

    Two rules keep the table honest:

    **A card expires.** ``expires_at`` is short by design. A leave preview is
    computed against a balance, and a balance moves; a button still live
    tomorrow is one somebody clicks having forgotten what it was for. An expired
    row is refused with a sentence saying so, never silently run.

    **A card is superseded.** Raising a new proposal for the same tool in the
    same conversation settles the older ones. Without it a thread accumulates
    live buttons, and "yes" becomes ambiguous in exactly the way this design
    exists to prevent -- the second question's answer applying to the first
    question's action.
    """

    class Status(models.TextChoices):
        PENDING = 'pending', 'Waiting for the user'
        ANSWERED = 'answered', 'Answered'
        # Declined, by the option every card carries whether or not it
        # declared one.
        CANCELLED = 'cancelled', 'Declined'
        EXPIRED = 'expired', 'Expired'
        # A newer card for the same tool replaced it.
        SUPERSEDED = 'superseded', 'Superseded'

    #: The only status a response may act on. Everything else is settled, and a
    #: settled card must not run: that is what makes a double-click, a replayed
    #: request and a stale browser tab all harmless.
    #:
    #: Deliberately out here rather than inside ``Status``. Django's
    #: ``TextChoices`` is an Enum, and a tuple assigned in its body becomes a
    #: member rather than a constant -- which fails at import with a message
    #: about strings that says nothing about what is wrong.
    OPEN_STATUSES = (Status.PENDING,)

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    conversation = models.ForeignKey(
        Conversation, on_delete=models.CASCADE, related_name='interactions'
    )
    # The assistant turn that raised it, so the card renders under the right
    # bubble when a thread is reopened.
    message = models.ForeignKey(
        Message, on_delete=models.CASCADE, related_name='interactions',
        null=True, blank=True,
    )

    # HRM's user id, matching Conversation.user_id. Denormalised rather than
    # reached through the conversation because every lookup filters on it, and
    # an ownership check that needs a join is one somebody eventually writes
    # without the join.
    user_id = models.UUIDField(db_index=True)

    kind = models.CharField(max_length=16)
    # What the browser sees. Safe to serialise wholesale.
    payload = models.JSONField(default=dict)

    # -- the half that never crosses the wire ----------------------------
    tool_name = models.CharField(max_length=64)
    arguments = models.JSONField(default=dict)
    # Whether answering this commits the action or asks the next question. A
    # multi-card flow -- which leave type? then: here is what that would be,
    # confirm? -- is how a small model gets through a four-fact form, and only
    # the last card in the chain reaches a handler. See agent.interactions.Stage.
    stage = models.CharField(max_length=16, default='commit')
    # The argument name the chosen option id is recorded under, when the choice
    # *is* the answer: picking a leave type means leave_policy_id='7'.
    option_argument = models.CharField(max_length=64, blank=True)

    status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.PENDING, db_index=True
    )
    chosen_option = models.CharField(max_length=64, blank=True)
    # The declared field values the user supplied. Stored as given, after
    # validation, so a rejection reason is recoverable from the row.
    response = models.JSONField(null=True, blank=True)
    # The ToolResult log from running it. What makes the row an audit record
    # rather than a piece of UI state.
    result = models.JSONField(null=True, blank=True)

    # Set by the client, unique across the table. A double-click, a retried
    # request after a dropped connection, or a refresh mid-write all arrive
    # carrying the same key, and the second one is answered from the row rather
    # than applied again. Without it, "approve" is one flaky network away from
    # being two approvals -- and HRM's own client deliberately does not retry
    # POSTs for the same reason.
    idempotency_key = models.CharField(max_length=128, unique=True, null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    answered_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            # The only two queries: this conversation's open cards (to supersede
            # them when a new one is raised), and this user's open cards.
            models.Index(
                fields=['conversation', 'status'], name='interaction_conv_status',
            ),
            models.Index(
                fields=['user_id', 'status'], name='interaction_user_status',
            ),
        ]

    def __str__(self):
        return f'{self.kind} for {self.tool_name} ({self.status})'

    @property
    def is_open(self):
        """Can this still be answered?

        Expiry is evaluated here rather than by a sweeper, because a sweeper
        that has not run yet would leave a stale card answerable -- and the one
        moment it matters is exactly the moment somebody is clicking it.
        """
        if self.status not in PendingInteraction.OPEN_STATUSES:
            return False
        return timezone.now() < self.expires_at

    @property
    def outcome(self):
        """What became of this card, in one word the browser may show.

        A settled card used to render "Confirmed." on the strength of its
        status alone, and ``answered`` is set whether the write succeeded or
        failed -- deliberately, because a failed write must not invite a second
        click. So a leave request HRM had refused sat on screen under a tick
        and the word "Confirmed.", directly above the assistant saying it had
        not worked. Whichever one the user believed, the panel had lied to them
        once.

        Derived from ``result`` rather than stored, so it cannot drift from the
        row it describes. Only the verdict crosses the wire, never the result
        itself: that holds HRM's own text and the arguments the call was made
        with, and this field exists to be rendered.
        """
        from agent.tools.results import Status as ResultStatus

        if self.status == PendingInteraction.Status.CANCELLED:
            return 'declined'
        if self.status == PendingInteraction.Status.EXPIRED:
            return 'expired'
        if self.status == PendingInteraction.Status.SUPERSEDED:
            return 'superseded'
        if self.status != PendingInteraction.Status.ANSWERED:
            return ''

        status = (self.result or {}).get('status')
        if status == ResultStatus.OK:
            return 'done'
        if status is None or status == ResultStatus.PROPOSED:
            # Answering asked the next question instead of finishing. Nothing
            # ran, so neither "Confirmed." nor "Failed" is true of it.
            return 'answered'
        return 'failed'

    def settle(self, status, *, option='', response=None, result=None):
        """Close the card. Idempotent by the caller checking ``is_open`` first."""
        self.status = status
        self.chosen_option = option or self.chosen_option
        if response is not None:
            self.response = response
        if result is not None:
            self.result = result
        self.answered_at = timezone.now()
        self.save(update_fields=[
            'status', 'chosen_option', 'response', 'result', 'answered_at',
        ])


class AgentRun(models.Model):
    """The record of one attempt to answer.

    Empty of behaviour until the agent loop lands. It exists now because the
    thing worth recording is not the answer -- that is the message -- but what
    the agent *did*: which tools it called, with what, and whether the user was
    asked to confirm. Adding that later without a place to put it is how a
    system ends up unable to explain its own actions.
    """

    class Status(models.TextChoices):
        RUNNING = 'running', 'Running'
        COMPLETE = 'complete', 'Complete'
        FAILED = 'failed', 'Failed'
        CANCELLED = 'cancelled', 'Cancelled'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    conversation = models.ForeignKey(
        Conversation, on_delete=models.CASCADE, related_name='runs'
    )
    message = models.OneToOneField(
        Message, on_delete=models.CASCADE, related_name='run', null=True, blank=True
    )

    status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.RUNNING, db_index=True
    )
    provider = models.CharField(max_length=32, blank=True)
    model = models.CharField(max_length=120, blank=True)

    # One entry per tool call: name, arguments, outcome, duration.
    steps = models.JSONField(default=list, blank=True)
    step_count = models.IntegerField(default=0)

    error = models.TextField(blank=True)
    started_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-started_at']

    def __str__(self):
        return f'AgentRun {self.id} ({self.status})'


class WorkState(models.Model):
    """What this conversation is currently working on, across turns.

    One row per conversation -- the primary key *is* the conversation's, so
    "load the state" is never a query that can return more than one answer.
    Written and read by :mod:`agent.work.state`, which owns the shape of
    ``state`` and is the only code that should be reading its keys; this
    model exists to hold it, not to know what is in it.

    A single ``JSONField`` rather than one column per concern (outcome,
    filters, pending question, ...) because the shape is still moving --
    Phase 3 adds resolved entity ids, Phase 4 adds evidence ids -- and a
    migration per new key would make this model the most-touched file in the
    whole effort for a set of fields nothing but :mod:`agent.work.state` ever
    reads directly. ``Message.grounding`` made the same call for the same
    reason; see its comment in this file.

    Deleted with the conversation it belongs to: this is working memory for
    an in-progress thread, not a record anyone needs once the thread itself
    is gone.
    """

    conversation = models.OneToOneField(
        Conversation, on_delete=models.CASCADE, primary_key=True,
        related_name='work_state',
    )
    state = models.JSONField(default=dict, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f'WorkState for {self.conversation_id}'


class Evidence(models.Model):
    """One real lookup, kept so a later turn can point back at what it saw.

    This is the record :mod:`agent.grounding`'s Phase 5 ``FigureCheck`` will
    check a sentence's numbers against, and what :mod:`agent.evidence.reuse`
    consults before letting a tool ask HRM or ERP the same question twice. It
    holds the *structured* answer -- ``values``, with units, not prose -- kept
    apart from ``ToolResult.text``/``Message.blocks['findings']`` for the same
    reason ``Message.grounding`` is apart from ``Message.content``: this is a
    record for the machinery, not something rendered verbatim.

    A row is written once, by :mod:`agent.loop` after a tool call returns
    :attr:`agent.tools.results.ToolResult.evidence`, and never updated --
    ``retrieved_at`` is exactly when this process asked, so a later row is
    always the newer answer, never a correction of an old one in place.

    ``scope``, ``provider``, ``period_start`` and ``period_end`` together are
    the *identity* :func:`agent.evidence.reuse.find` matches on. All four must
    agree exactly with a new request before an old row may answer it -- a
    wider or narrower scope, or a period that merely overlaps, is a different
    question, not the same one asked again.

    Deleted with the conversation it belongs to, exactly like
    :class:`WorkState`: this is what one thread was told, not a company-wide
    fact table another conversation could borrow from.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    conversation = models.ForeignKey(
        Conversation, on_delete=models.CASCADE, related_name='evidence',
    )
    # The assistant turn this was fetched for, so a reopened thread can trace
    # a figure back to the exact bubble that reported it.
    message = models.ForeignKey(
        Message, on_delete=models.CASCADE, related_name='evidence',
    )

    # Where this came from. `service` is 'hrm' or 'erp'; `provider` is the
    # dataset/provider key the source system itself uses (e.g.
    # 'attendance.summary', matching `dashboard.core.provider.PROVIDERS`'s
    # keys one-for-one) -- kept apart from `tool_name` because one AI tool
    # (`query_dataset`) speaks for many providers, and reuse matches on the
    # provider actually queried, not the tool that happened to ask.
    service = models.CharField(max_length=16, blank=True)
    provider = models.CharField(max_length=64, blank=True, db_index=True)
    tool_name = models.CharField(max_length=64, blank=True)

    # What was actually sent, after the executor's own cleaning and scoping --
    # not what the model typed. Read back rather than re-derived, so auditing
    # this row never has to reconstruct the call from context.
    params = models.JSONField(default=dict, blank=True)

    # Company/location scope this answer covers, plus whatever filters the
    # provider itself applied (its own `filters_applied`). Structured, not a
    # sentence, because `evidence.reuse.find` compares it by equality.
    scope = models.JSONField(default=dict, blank=True)

    period_start = models.DateField(null=True, blank=True)
    period_end = models.DateField(null=True, blank=True)

    # `retrieved_at` is when this row was written here (auto); `computed_at`
    # is when the source service actually computed the figure, copied from
    # its own freshness envelope (`dashboard.core.provider.AnalyticsProvider.
    # _envelope`'s `computed_at`, or ERP's equivalent). A cache hit means the
    # two differ by more than a few seconds -- that gap is the whole reason
    # both exist rather than one.
    retrieved_at = models.DateTimeField(auto_now_add=True, db_index=True)
    computed_at = models.DateTimeField(null=True, blank=True)

    # The provider's own `cache_ttl` at the moment this was fetched, copied
    # rather than looked up again later: a provider's ttl can change on
    # deploy, and reuse must judge a row by the freshness rule that was true
    # when it was written. `None` means the provider never caches
    # (`cache_ttl = None` on the HRM/ERP side means "never cache"), so
    # `evidence.reuse.find` never treats a `None`-ttl row as still good,
    # however recently it was retrieved.
    ttl_seconds = models.IntegerField(null=True, blank=True)

    # Reserved for the day a provider's metric definitions change under a
    # dataset name that stays the same. Not read by anything yet.
    metric_version = models.CharField(max_length=32, blank=True)

    # The structured numbers this evidence actually asserts, with units, kept
    # apart from the tool's rendered prose so a later sentence's numbers can
    # be checked against this rather than against text.
    values = models.JSONField(default=dict, blank=True)
    coverage = models.JSONField(null=True, blank=True)

    # ids (as strings) of other Evidence rows this one was computed from -- a
    # comparison's delta derived from two raw lookups, say. Empty for a plain
    # lookup.
    derived_from = models.JSONField(default=list, blank=True)

    class Meta:
        ordering = ['-retrieved_at']
        indexes = [
            # `evidence.reuse.find`'s exact query: one conversation's rows for
            # one provider and period, newest first, so a match is found (or
            # ruled out) without scanning the whole conversation's evidence.
            models.Index(
                fields=['conversation', 'provider', 'period_start', 'period_end'],
                name='evidence_reuse_lookup',
            ),
        ]

    def __str__(self):
        return f'Evidence({self.provider}) for {self.conversation_id}'
