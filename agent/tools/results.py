"""What came back from doing something, in a shape that cannot be misread.

A handler never returns bare data. It returns one of these, and the difference
between the outcomes below is the difference between an assistant that is
trusted and one that is not.

The incident that motivated all of this went: the model said "I've checked your
leave balance, you have sufficient sick leave available. I've applied for 1 day
of sick leave." Nothing had been checked and nothing had been applied. Read
closely, that is *two* fabrications of different kinds — an invented read and
an invented write — and both were available because there was no record, at
any point in the turn, of what had actually happened.

:class:`ToolResult` is that record. Every outcome is a distinct ``status``, and
the four failures are kept apart because they need four different sentences
from the assistant:

``OK``          it ran, here is the data.
``EMPTY``       it ran, and the honest answer is "there is nothing".
``DENIED``      the caller may not do this. Their access, not a fault.
``UNAVAILABLE`` HRM or ERP could not be reached. Temporary, not a denial.
``INVALID``     the model asked for something incoherent. Ours to fix, not theirs.
``REFUSED``     this service declined -- a write while degraded, a location
                outside the caller's access, a confirmation not yet given.

Collapsing ``EMPTY`` into ``OK`` is the mistake that sounds harmless and is
not. "You have no pending approvals" and "I could not read your approvals" are
opposite statements, and a model handed an empty list with no label will pick
whichever sounds more helpful.

``DENIED`` and ``UNAVAILABLE`` are likewise never merged: telling somebody they
lack permission when in fact HRM was down teaches them they have lost access
they still hold, and they will go and ask an administrator to fix a thing that
is not broken.
"""
from dataclasses import dataclass, field


class Status:
    OK = 'ok'
    EMPTY = 'empty'
    DENIED = 'denied'
    UNAVAILABLE = 'unavailable'
    INVALID = 'invalid'
    REFUSED = 'refused'

    #: Statuses where the tool genuinely reached the far side and got an
    #: answer. The grounding ledger treats only these as evidence that the
    #: assistant knows something.
    EVIDENCE = frozenset({OK, EMPTY})


@dataclass
class ToolResult:
    """One tool invocation's outcome."""

    status: str
    #: Compacted, human-readable text for the model. Not JSON: a small model
    #: reading a nested JSON blob spends its attention parsing rather than
    #: answering, and a large one does not need the braces either. Built by the
    #: tool from its own data, where the field names are known.
    text: str = ''
    #: The structured data, kept for logs, for the frontend, and for the
    #: analysis helpers. Never put in the prompt verbatim.
    data: object = None
    #: What the answer covers, when that is narrower than the question.
    #: Rendered to the user, so "across Gazipur and Savar" can be said rather
    #: than implied. See :mod:`agent.tools.executor`.
    scope_note: str = ''
    #: Where this reached. Copied from the spec so a ledger entry is
    #: self-describing.
    service: str = ''
    mutating: bool = False
    #: For DENIED: which permission was missing, in HRM's vocabulary.
    missing_permissions: tuple = field(default_factory=tuple)

    @property
    def is_evidence(self):
        """Did this produce knowledge the assistant may assert?"""
        return self.status in Status.EVIDENCE

    @property
    def performed_write(self):
        """Did this actually change something?

        The only thing that entitles a reply to say "done". ``mutating`` alone
        is not enough — a write that was denied, refused or unreachable changed
        nothing, and this is exactly the distinction the incident blurred.
        """
        return self.mutating and self.status == Status.OK

    def for_model(self, limit=None):
        """The text the model sees, bounded.

        Prefixed with the status word because a model that skims — and a 3B
        model skims — must not read a refusal as data. "DENIED: ..." at the
        front survives skimming in a way a polite sentence does not.
        """
        body = self.text or ''
        if self.scope_note and self.status in Status.EVIDENCE:
            body = f'{body}\n(Scope: {self.scope_note})'
        if limit and len(body) > limit:
            # Trimmed at a line boundary where possible: half a table row reads
            # as data and invites the model to complete it from imagination.
            cut = body.rfind('\n', 0, limit)
            body = body[:cut if cut > limit // 2 else limit] + '\n... (truncated)'
        return f'{self.status.upper()}: {body}'.strip()

    def to_log(self):
        return {
            'status': self.status,
            'service': self.service,
            'mutating': self.mutating,
            'scope_note': self.scope_note,
            'missing_permissions': list(self.missing_permissions),
        }


# -- constructors, so a handler never has to remember the field names --------

def ok(text, data=None, scope_note='', **kwargs):
    return ToolResult(Status.OK, text=text, data=data, scope_note=scope_note, **kwargs)


def empty(text, scope_note='', **kwargs):
    """Nothing to report, and that is the answer.

    ``text`` should read as a finding, not as an apology: "You have no leave
    requests in 2026" rather than "no results".
    """
    return ToolResult(Status.EMPTY, text=text, scope_note=scope_note, **kwargs)


def denied(text, missing_permissions=(), **kwargs):
    return ToolResult(Status.DENIED, text=text,
                      missing_permissions=tuple(missing_permissions), **kwargs)


def unavailable(text, **kwargs):
    return ToolResult(Status.UNAVAILABLE, text=text, **kwargs)


def invalid(text, **kwargs):
    return ToolResult(Status.INVALID, text=text, **kwargs)


def refused(text, **kwargs):
    return ToolResult(Status.REFUSED, text=text, **kwargs)
