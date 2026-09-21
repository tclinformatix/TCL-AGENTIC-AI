"""Asking the user something, in a shape a click can answer.

An assistant that can only emit prose can only ever *suggest* an action. To act
it has to be able to ask a question whose answer is unambiguous -- and the
answer has to come back as data, not as another sentence for the model to
re-interpret. That re-interpretation step is exactly where the original incident
lived: the model read "yes" out of the conversation and decided for itself what
had been agreed to.

So a card is a contract with two halves, and the split is the whole design:

* **What the user sees** -- title, summary, a few facts, some options. That is
  the ``payload``, and it is the only part that crosses to the browser.
* **What would run** -- the tool name and its already-validated arguments. Those
  stay on the ``PendingInteraction`` row, server side, and the browser is never
  told them.

A click therefore says "the user chose the option labelled ``submit``". It
cannot say "run ``apply_for_leave`` with these dates", because nothing in the
wire format can express that. A tampered request can pick a different *option*
of the ones offered; it cannot pick a different action, a different employee, or
a different date range.

Five kinds, and no more than five. Each exists because a real leave flow needs
it, and the temptation to add a sixth for a slightly different shade of question
should be resisted -- every kind is a branch the frontend has to render
correctly in both themes, and a vocabulary the model has to pick from.

``CONFIRM``
    Yes or no on something fully described. "Submit this leave request?"

``CHOICE``
    One of several named things. Which leave type; which of your four pending
    requests. Also what a small model gets *instead* of a form, one question at
    a time -- see :attr:`Budget.max_interaction_fields`.

``MULTI_CHOICE``
    Several of several. Bulk approve: a checkbox list and a count.

``INPUT``
    Free text that the far side requires. Rejecting leave without a comment is a
    400 from HRM, so "reject this" is never a yes/no question.

``FORM``
    A handful of named fields at once. What a capable model uses to turn one
    sentence into one question instead of four.

Every card carries an expiry. A button that is still live an hour later is a
button somebody clicks having forgotten what it was for, and the balance it was
computed against has moved since.
"""
import uuid
from dataclasses import dataclass, field


class Stage:
    """What answering a card does next.

    Most cards commit: the user says yes and the write happens. But a small
    model cannot reliably collect four facts in one turn, and asking it to try
    produces a card half-filled with invention. So a flow may take more than one
    card, and a card may resolve into the *next question* rather than into a
    write.

    ``COMMIT``
        Run the tool's handler. The write. The default, and what a
        ``CONFIRM`` card almost always is.

    ``PREVIEW``
        Run the tool's preview again, with what the user just supplied folded
        into the arguments. Produces another card. This is how "apply for
        leave" becomes *which kind? → here is what that would be, confirm?*
        without the model having to hold the whole thing in its head.

    The two-stage flow changes nothing about safety, and it is worth being
    precise about why: a ``PREVIEW`` stage runs the preview, which by
    definition does not write. Only the final ``COMMIT`` card reaches a handler,
    and it is the one whose facts the user actually read.
    """

    COMMIT = 'commit'
    PREVIEW = 'preview'


class Kind:
    CONFIRM = 'confirm'
    CHOICE = 'choice'
    MULTI_CHOICE = 'multi_choice'
    INPUT = 'input'
    FORM = 'form'

    ALL = (CONFIRM, CHOICE, MULTI_CHOICE, INPUT, FORM)

    #: Kinds whose answer is a set rather than a single pick. Kept as a set
    #: rather than tested inline, because the validation and the frontend both
    #: branch on it and they must agree.
    MULTIPLE = frozenset({MULTI_CHOICE})


#: Option ids the runtime understands without a tool being consulted. A card
#: that offers no way out is a trap, so every card gets one of these appended if
#: it does not declare one itself.
DECLINE = 'decline'

#: How a button looks. Deliberately a tiny vocabulary the frontend maps onto its
#: own Bootstrap variants, rather than letting a handler name a CSS class --
#: that would put styling decisions in the tool catalogue.
class Variant:
    PRIMARY = 'primary'
    DANGER = 'danger'
    NEUTRAL = 'neutral'


#: What an option *is*, as opposed to how it looks.
#:
#: A checkbox card carries two sorts of option in one list: the things being
#: ticked, and the button that applies the ticks. The frontend has to tell them
#: apart, and inferring it from the variant ("the primary one is the button")
#: works until somebody styles a pick, at which point the card renders a row of
#: buttons that each approve everything. So it is stated.
ROLE_ACTION = 'action'
ROLE_PICK = 'pick'


@dataclass(frozen=True)
class Option:
    """One thing the user can pick."""

    id: str
    label: str
    variant: str = Variant.NEUTRAL
    #: Shown under the label. Use it for the consequence, not for a restatement.
    hint: str = ''
    #: ``ROLE_ACTION`` (a button) or ``ROLE_PICK`` (a checkbox). Only a
    #: ``MULTI_CHOICE`` card has both.
    role: str = ROLE_ACTION

    def to_payload(self):
        data = {
            'id': self.id, 'label': self.label, 'variant': self.variant,
            'role': self.role,
        }
        if self.hint:
            data['hint'] = self.hint
        return data


@dataclass(frozen=True)
class Field:
    """One value the user supplies.

    ``name`` is matched against the arguments the tool will receive. Only
    declared fields are accepted from a response, and only after coercion --
    see :func:`validate_response`.
    """

    name: str
    label: str
    type: str = 'text'          # text | date | number | select | textarea
    required: bool = False
    placeholder: str = ''
    #: For ``select``: the allowed values, as ``Option``s.
    options: tuple = field(default_factory=tuple)
    #: Prefilled from what the model already worked out, so a capable model can
    #: turn one sentence into one confirmation rather than an interrogation.
    value: object = None
    max_length: int = 2000

    def to_payload(self):
        data = {
            'name': self.name, 'label': self.label, 'type': self.type,
            'required': self.required,
        }
        if self.placeholder:
            data['placeholder'] = self.placeholder
        if self.options:
            data['options'] = [option.to_payload() for option in self.options]
        if self.value is not None:
            data['value'] = self.value
        return data


@dataclass(frozen=True)
class Fact:
    """One label/value pair on the card.

    Facts are computed in Python and shown verbatim. This is where "3 days",
    "9 days left afterwards" and "spans two calendar years" belong -- numbers
    the user is about to act on must not have been through a language model.
    """

    label: str
    value: str
    #: Draws attention without being a warning. For the number that changed.
    emphasis: bool = False

    def to_payload(self):
        data = {'label': self.label, 'value': self.value}
        if self.emphasis:
            data['emphasis'] = True
        return data


@dataclass
class Interaction:
    """A question put to the user, and privately, what answering it would do."""

    kind: str
    title: str
    #: One line under the title. The whole action in the user's words.
    summary: str = ''
    facts: tuple = field(default_factory=tuple)
    #: Things that should give someone pause. Rendered distinctly, never merged
    #: into ``facts`` -- "spans two calendar years" and "3 days" are not the
    #: same kind of statement and must not look alike.
    warnings: tuple = field(default_factory=tuple)
    fields: tuple = field(default_factory=tuple)
    options: tuple = field(default_factory=tuple)
    references: tuple = field(default_factory=tuple)

    #: -- server side only, never in ``to_payload`` --
    #: The tool to run on acceptance, and the arguments to run it with. These
    #: are the executor's *cleaned, scope-applied* arguments, not the model's
    #: raw call, so what runs on the click is what was validated when the card
    #: was built.
    tool_name: str = ''
    arguments: dict = field(default_factory=dict)
    #: Whether answering this commits or asks the next question. See
    #: :class:`Stage`.
    stage: str = Stage.COMMIT
    #: The argument name the chosen option's id should be recorded under. Set
    #: on a ``CHOICE`` whose options *are* the answer -- picking a leave type
    #: means ``leave_policy_id='7'``. Without it the choice would be recorded
    #: only as "they picked option 7", which the next stage cannot use.
    option_argument: str = ''

    id: str = field(default_factory=lambda: str(uuid.uuid4()))

    def __post_init__(self):
        if self.kind not in Kind.ALL:
            raise ValueError(f'Unknown interaction kind: {self.kind!r}')
        if not self.options:
            raise ValueError('An interaction with no options cannot be answered')
        # Always a way out. A card whose only buttons commit to something is one
        # people answer by closing the panel, which leaves the row pending and
        # the assistant waiting on an answer that will never come.
        if not any(option.id == DECLINE for option in self.options):
            self.options = tuple(self.options) + (
                Option(DECLINE, 'Not now', Variant.NEUTRAL),
            )

    # -- the halves ------------------------------------------------------

    def to_payload(self):
        """What crosses to the browser.

        Note what is absent: ``tool_name`` and ``arguments``. That absence is
        the security property, so it is asserted in the tests rather than left
        to whoever next adds a field to this dataclass.
        """
        payload = {
            'id': self.id,
            'kind': self.kind,
            'title': self.title,
        }
        if self.summary:
            payload['summary'] = self.summary
        if self.facts:
            payload['facts'] = [fact.to_payload() for fact in self.facts]
        if self.warnings:
            payload['warnings'] = list(self.warnings)
        if self.fields:
            payload['fields'] = [f.to_payload() for f in self.fields]
        payload['options'] = [option.to_payload() for option in self.options]
        if self.references:
            payload['references'] = [dict(ref) for ref in self.references]
        return payload

    def option(self, option_id):
        for option in self.options:
            if option.id == option_id:
                return option
        return None

    def field_named(self, name):
        for declared in self.fields:
            if declared.name == name:
                return declared
        return None

    def describe_for_model(self):
        """The card, compacted into a line the model can refer to.

        Not the payload: the model does not need the button variants, and a
        JSON blob of them is tokens it spends parsing instead of writing the
        sentence that introduces the card.
        """
        parts = [self.title]
        if self.summary:
            parts.append(self.summary)
        for fact in self.facts:
            parts.append(f'{fact.label}: {fact.value}')
        for warning in self.warnings:
            parts.append(f'Note: {warning}')
        return ' | '.join(parts)


# ---------------------------------------------------------------------------
# Validating an answer
# ---------------------------------------------------------------------------

class InvalidResponse(Exception):
    """The answer does not fit the question that was asked."""


def validate_response(interaction, option_id, values=None):
    """Turn a click into arguments, or refuse it.

    Returns ``(option, extra_arguments)``. Everything about the response is
    checked against the card as it was *stored*, never against anything the
    browser sent alongside: the option must be one that was offered, and only
    declared fields survive.

    The undeclared-field rule is the one worth stating plainly. A response
    carrying ``{'employee_id': 'someone-else'}`` for a card that never asked for
    an employee does not fail -- it is **dropped**, and the stored arguments
    decide who the action is about. Failing would be equivalent security and
    worse behaviour: browsers and proxies add things, and a card that errors
    because of an extra key is a card nobody can answer.
    """
    option = interaction.option(option_id)
    if option is None:
        offered = ', '.join(o.id for o in interaction.options)
        raise InvalidResponse(
            f'{option_id!r} is not one of the options offered ({offered}).'
        )

    # Declining never needs values, and must never be blocked by a required
    # field: "Not now" has to work even when the form is half-filled.
    if option.id == DECLINE:
        return option, {}

    supplied = values if isinstance(values, dict) else {}
    extra = {}

    for declared in interaction.fields:
        raw = supplied.get(declared.name, declared.value)
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            if declared.required:
                raise InvalidResponse(f'{declared.label} is required.')
            continue
        extra[declared.name] = _coerce_field(declared, raw)

    return option, extra


def _coerce_field(declared, raw):
    if declared.type == 'number':
        try:
            return int(str(raw).strip())
        except (TypeError, ValueError):
            raise InvalidResponse(f'{declared.label} must be a number.')

    if declared.type == 'select':
        allowed = {option.id for option in declared.options}
        if allowed and str(raw) not in allowed:
            raise InvalidResponse(f'{raw!r} is not a valid choice for {declared.label}.')
        return str(raw)

    text = str(raw).strip()
    if len(text) > declared.max_length:
        # Truncated rather than refused. The far side has its own limits and
        # will say so; losing a long rejection reason to a validation error the
        # user cannot see the boundary of is worse than a clipped one.
        text = text[:declared.max_length]
    return text


def selected_ids(option, values):
    """The ids a ``MULTI_CHOICE`` answer picked.

    Kept apart from :func:`validate_response` because the selection is not a
    field -- it is the answer itself -- and threading it through the field
    machinery would mean declaring a field whose value is a list, which none of
    the other kinds need.
    """
    raw = (values or {}).get('selected')
    if not isinstance(raw, (list, tuple)):
        return ()
    return tuple(str(item) for item in raw if str(item).strip())

#: What to tell the model when a card is about to appear under its reply.
#:
#: Every card already renders the facts that matter -- whose leave, which type,
#: which dates, how many days, what it leaves in the balance -- from data the
#: server computed. The model restating them adds nothing and costs something:
#: asked for "one short sentence about the request", ``llama3.2:3b`` produced
#: invented date ranges, an invented day count, and once the literal text
#: "[current date]", all sitting directly above a card showing the real values.
#:
#: Measured at 6/6 consistent and correct with this note, against replies that
#: contradicted their own card without it. The card states; the sentence asks.
ON_SCREEN = (
    "A card showing the full details is already on screen directly below your "
    "reply. Do NOT restate any of them -- no dates, no number of days, no "
    "names, no leave type. Write ONE short sentence asking the user to check "
    "the card and confirm."
)
