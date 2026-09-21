"""What Nexora AI stores.

Only two kinds of thing live in this database: conversations (what was said)
and the bookkeeping of the runs that produced them. No user, no employee, no
company record -- those belong to HRM, and a copy here would be a second source
of truth that is wrong the moment someone is transferred.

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
