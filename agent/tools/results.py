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
``REFUSED``     this service declined -- a write while degraded, or a location
                outside the caller's access.
``PROPOSED``    nothing happened yet, and the user has been asked. A write tool
                that needs confirmation returns this from its *preview*; the
                write itself runs later, from a click, down a path the model is
                not part of.

``PROPOSED`` is the newest and the one most easily got wrong, so it is worth
being explicit: it is **not** evidence and **not** a write. A turn that raised a
proposal has looked nothing up and changed nothing, and
:mod:`agent.grounding` must keep refusing "I've applied it" exactly as it would
have before the proposal existed. The whole value of the two-phase design is
that the gap between "offered to do it" and "did it" stays visible in the
ledger, and collapsing ``PROPOSED`` into ``OK`` would close it.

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
    PROPOSED = 'proposed'

    #: Statuses where the tool genuinely reached the far side and got an
    #: answer. The grounding ledger treats only these as evidence that the
    #: assistant knows something.
    #:
    #: ``PROPOSED`` is deliberately absent. A preview call does reach HRM -- the
    #: leave preview endpoint is a real lookup -- but what it produces is a
    #: question put to the user, not a finding the assistant may assert. Letting
    #: it count would license "your balance is 12 days" off the back of an
    #: unconfirmed draft.
    EVIDENCE = frozenset({OK, EMPTY})


@dataclass
class ToolResult:
    """One tool invocation's outcome."""

    status: str
    #: Compacted, human-readable text. Not JSON: a small model reading a
    #: nested JSON blob spends its attention parsing rather than answering, and
    #: a large one does not need the braces either. Built by the tool from its
    #: own data, where the field names are known.
    #:
    #: **Two audiences read this**, which is the thing to hold on to when
    #: writing one. The model reads it through :meth:`for_model`; the user
    #: reads it in the findings panel beneath the reply, where it is rendered
    #: verbatim. So it must be a statement of fact and nothing else. Anything
    #: addressed to the model -- "Tell the user exactly this reason", "Do NOT
    #: say it is approved" -- goes in ``note`` instead, or it is published to
    #: the person as if the assistant were talking about them in the third
    #: person.
    text: str = ''
    #: Instructions for the model, which the user never sees.
    #:
    #: Kept apart from ``text`` rather than trusted to phrasing, because the
    #: leak is silent: a handler that writes a stage direction into ``text``
    #: still works, still reads correctly in the prompt, and shows the user a
    #: sentence bossing an invisible third party around. It happened on the
    #: apply-for-leave clash, which published "Tell the user exactly this
    #: reason." underneath the reason.
    note: str = ''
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

    #: For PROPOSED: the card to put in front of the user, as built by
    #: :mod:`agent.interactions`. Carries only what is safe to show -- the tool
    #: name and the arguments that would run are held server-side on the
    #: ``PendingInteraction`` row, so a click can name an option but never an
    #: action.
    interaction: object = None

    #: Places in Nexora this answer points at, as
    #: ``({'label': ..., 'href': ...},)`` with **relative** hrefs. Built by the
    #: handler from ids it got back from HRM, never by the model: a model that
    #: writes its own URLs invents leave ids, and rendering model text as markup
    #: is the thing the frontend deliberately does not do.
    references: tuple = field(default_factory=tuple)

    #: The same answer as ``text``, laid out for a person: a title, a few
    #: headline figures, a table of rows, and notes -- see :func:`layout`.
    #: The findings panel renders this when it is present and falls back to
    #: ``text`` when it is not. ``text`` stays the single thing the model
    #: reads; this never reaches the prompt, so nothing here can be a figure
    #: the model has not also been given.
    display: object = None

    #: Durable, structured facts this call actually retrieved, as
    #: :class:`~agent.evidence.record.EvidenceRecord`. Additive: the tools
    #: that predate Phase 4 return nothing here and are unaffected -- ``text``
    #: and ``data`` still carry everything they always did. Persisted by
    #: :mod:`agent.loop` into :class:`conversations.models.Evidence` once the
    #: turn's message is known; a handler never touches that table directly,
    #: the same way it never touches ``Message`` or ``Conversation``.
    evidence: tuple = field(default_factory=tuple)

    @property
    def for_user(self):
        """The text as a person should read it.

        What the findings panel renders. ``note`` is deliberately absent: it is
        the half of the result addressed to the model, and the user reading the
        assistant being instructed is the bug this property exists to make
        impossible to reintroduce by accident.
        """
        return (self.text or '').strip()

    @property
    def is_evidence(self):
        """Did this produce knowledge the assistant may assert?"""
        return self.status in Status.EVIDENCE

    @property
    def is_proposal(self):
        """Is this a question put to the user rather than an outcome?"""
        return self.status == Status.PROPOSED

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
        if self.note:
            body = f'{body}\n{self.note}'.strip()
        if self.scope_note and self.status in Status.EVIDENCE:
            body = f'{body}\n(Scope: {self.scope_note})'
        if limit and len(body) > limit:
            # Trimmed at a line boundary where possible: half a table row reads
            # as data and invites the model to complete it from imagination.
            cut = body.rfind('\n', 0, limit)
            body = body[:cut if cut > limit // 2 else limit] + '\n... (truncated)'
        return f'{self.status.upper()}: {body}'.strip()

    def to_log(self):
        record = {
            'status': self.status,
            'service': self.service,
            'mutating': self.mutating,
            'scope_note': self.scope_note,
            'missing_permissions': list(self.missing_permissions),
        }
        # Which card was raised, so the stored turn explains why the assistant
        # stopped and asked. Without it a proposal turn reads in the logs as a
        # tool call that did nothing.
        interaction_id = getattr(self.interaction, 'id', None)
        if interaction_id:
            record['interaction'] = str(interaction_id)
        if self.references:
            record['references'] = [dict(ref) for ref in self.references]
        return record


# -- constructors, so a handler never has to remember the field names --------

#: Rows a table carries to the browser. Past this the table says how many
#: were left out, the same way ``text`` does.
DISPLAY_ROWS = 200


def layout(title='', facts=(), columns=(), rows=(), align=(), notes=(), total=None):
    """A result laid out for the findings panel.

    ``facts`` are ``(label, value)`` pairs for the headline figures. ``rows``
    are lists of cell strings under ``columns``; ``align`` marks a column
    ``'right'`` for figures. Everything is a string already formatted in
    Python -- the browser lays it out and computes nothing.

    One paragraph of running text was the alternative, and it is what this
    replaces: "has 1 budget item(s) in budget ... planned at 70,000.00 --
    70,000.00 raw material. - 1st Class Brick: 5,000 Hr. @ 14.00 = ..." is
    every figure a person wants, in a shape nobody can scan.
    """
    rows = [[('' if cell is None else str(cell)) for cell in row] for row in rows]
    shown = rows[:DISPLAY_ROWS]
    count = total if total is not None else len(rows)
    return {
        'title': str(title or ''),
        'facts': [{'label': str(label), 'value': str(value)}
                  for label, value in facts if value not in (None, '')],
        'columns': [str(column) for column in columns],
        'align': list(align),
        'rows': shown,
        'row_count': count,
        'notes': [str(note) for note in notes if note]
                 + ([f'Showing {len(shown)} of {count} rows.']
                    if count > len(shown) else []),
    }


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


def proposed(text, interaction, **kwargs):
    """Nothing done; the user has been shown a card and asked.

    ``text`` is written for the model and should say plainly that **nothing has
    happened yet** and that the user has been asked -- a model handed a cheerful
    summary of a draft will announce it as done. The phrasing that works is
    imperative: "Ask them to confirm using the card shown. Do not say it is
    submitted."

    The reply the model then writes is the one sentence of this flow that has to
    be a question or a statement of intent, and both are already safe:
    :mod:`agent.grounding` never blocks a question, and a promise to write is
    supported once a write tool has been offered this turn.
    """
    return ToolResult(Status.PROPOSED, text=text, interaction=interaction,
                      mutating=True, **kwargs)
