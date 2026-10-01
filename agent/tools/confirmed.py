"""Running a write the user has agreed to.

This is the second half of the two-phase write, and the important thing about it
is what is *not* here: there is no model. Nothing in this module consults the
language model, reads the conversation, or re-derives what was meant. The card
said what would happen, the user clicked, and this runs the arguments that were
stored when the card was built.

That is the whole safety argument, so it is worth stating as a property rather
than as a hope. For a write to occur, all of these must be true:

1. A tool declared ``mutating=True`` and supplied a preview.
2. The caller held the HRM ``(feature, action)`` pair *when the card was built*
   -- and still holds it now, because this re-resolves rather than trusting the
   earlier answer.
3. A person clicked an option that was offered on that card.
4. The card is still open: not answered, not declined, not superseded, not
   expired.

The model is involved in exactly none of those. It chose which question to ask.
A model that asks the wrong question gets a card the user declines, which is a
bad experience and not a bad write.

**Access is re-resolved, not remembered.** A card can sit for half an hour, and
a person can lose a permission in that time -- a role change, a transfer, an
administrator revoking a grant after a mistake. Trusting the snapshot from when
the card was built would make every proposal a half-hour window in which a
revocation does not apply. So the snapshot is fetched again and the same
:func:`agent.capabilities.resolve` runs against it. HRM checks a third time when
the call lands, with the caller's own token, and is the real authority.

**The result is the record.** What comes back is an ordinary
:class:`~agent.tools.results.ToolResult`, which means the grounding ledger can
hold it and :class:`~agent.grounding.ClaimGate` can check the narration against
it. When the write really happened, "I've submitted your leave request" is a
supported claim for the first time in this service's history -- and when it
failed, exactly the same machinery that caught the original fabrication refuses
to let the assistant say it worked.
"""
import logging

from authentication.access_client import AccessUnavailable, snapshot_for
from service_gateway.client import ServiceError

from ..capabilities import resolve
from ..interactions import (
    DECLINE,
    InvalidResponse,
    Kind,
    Stage,
    selected_ids,
    validate_response,
)
from .executor import _apply_scope
from .registry import get_tool
from .results import Status, ToolResult, refused, unavailable

logger = logging.getLogger('nexora_ai.agent')


class Outcome:
    """What came of a click, for the endpoint to act on.

    Separate from ``ToolResult`` because a declined card produces no tool call
    at all, and inventing a ``ToolResult`` to represent "the user said no" would
    put a non-event in the ledger.
    """

    __slots__ = ('status', 'result', 'message', 'interaction', 'option_id',
                 'follow_on')

    def __init__(self, status, *, result=None, message='', interaction=None,
                 option_id='', follow_on=None):
        #: One of ``PendingInteraction.Status``.
        self.status = status
        #: The ``ToolResult``, when a tool ran. ``None`` for a decline.
        self.result = result
        #: A sentence for the user, written here. Used verbatim when the model
        #: cannot be reached, and as the ground truth the model narrates from
        #: when it can.
        self.message = message
        self.interaction = interaction
        #: Which option was picked, so the row can record it. Carried here
        #: rather than read back off the row, which has not been written yet.
        self.option_id = option_id
        #: The next card, when answering this one asked another question rather
        #: than finishing. The endpoint stores and streams it.
        self.follow_on = follow_on

    @property
    def wrote(self):
        return bool(self.result and self.result.performed_write)


def execute_confirmed(interaction, user, user_token, option_id, values=None):
    """Run what a card promised, or decline it.

    ``interaction`` is a ``conversations.models.PendingInteraction`` row. The
    caller is responsible for having loaded it filtered by owner and for having
    checked :attr:`~conversations.models.PendingInteraction.is_open`; both are
    re-checked here anyway, because this function is the one place a write can
    happen and it should not depend on its caller to be safe.
    """
    from conversations.models import PendingInteraction

    if not interaction.is_open:
        return Outcome(
            interaction.status if interaction.status != PendingInteraction.Status.PENDING
            else PendingInteraction.Status.EXPIRED,
            message=_settled_message(interaction),
            interaction=interaction,
        )

    spec = get_tool(interaction.tool_name)
    if spec is None:
        # The catalogue changed under a live card -- a tool renamed or removed
        # between the question and the answer. Refused rather than guessed at.
        logger.warning(
            "Interaction %s names tool %r, which no longer exists",
            interaction.id, interaction.tool_name,
        )
        return Outcome(
            PendingInteraction.Status.EXPIRED,
            message=(
                "That action is no longer available, so nothing was done. "
                "Please ask again and I will set it up afresh."
            ),
            interaction=interaction,
        )

    card = _rebuild_card(interaction)
    try:
        option, extra = validate_response(card, option_id, values)
    except InvalidResponse as exc:
        # Not settled: the card stays open so the user can answer it properly.
        return Outcome(
            PendingInteraction.Status.PENDING,
            message=str(exc),
            interaction=interaction,
        )

    if option.id == DECLINE:
        return Outcome(
            PendingInteraction.Status.CANCELLED,
            message="No problem — I haven't done anything.",
            interaction=interaction,
            option_id=option.id,
        )

    result = _run(spec, interaction, extra, user, user_token, option, card, values)

    if result.status == Status.PROPOSED and result.interaction is not None:
        # The flow moved on rather than finishing: the user picked a leave type
        # and is now being shown what that leave would be. This card is done --
        # it was answered -- and a new one takes its place. The write has still
        # not happened, and `wrote` stays False, so nothing downstream can
        # announce it as though it had.
        result.interaction.tool_name = spec.name
        result.interaction.arguments = dict(result.interaction.arguments or {})
        return Outcome(
            PendingInteraction.Status.ANSWERED,
            result=result,
            message='',
            interaction=interaction,
            option_id=option.id,
            follow_on=result.interaction,
        )

    # Answered whether or not it succeeded, and that is deliberate. A failed
    # write is not an invitation to click again: the failure may have been a
    # timeout on a call that landed, and a second click would then approve the
    # same leave twice. It is the same reasoning that stops `ServiceClient`
    # retrying a POST. The user re-asks instead, and gets a fresh card built
    # against whatever HRM actually holds now.
    return Outcome(
        PendingInteraction.Status.ANSWERED,
        result=result,
        message=_outcome_message(result),
        interaction=interaction,
        option_id=option.id,
    )


# ---------------------------------------------------------------------------
# internals


def _run(spec, interaction, extra, user, user_token, option, card, values):
    """The write itself, with every check re-run."""
    try:
        access = snapshot_for(user, user_token=user_token)
    except AccessUnavailable as exc:
        # The same rule as everywhere else in this service: "we could not ask"
        # is never "you may not". Refused, and explicitly as an outage, because
        # telling somebody they have lost a permission they still hold sends
        # them to an administrator to fix something that is not broken.
        logger.warning("No access snapshot when confirming %s: %s", interaction.id, exc)
        return unavailable(
            "Your permissions could not be checked just now, so nothing was "
            "changed. Please try again in a moment.",
            service=spec.service, mutating=spec.mutating,
        )

    # Resolved against this one spec, not the whole catalogue. Cheaper, and
    # more honest about the question being asked: whether *this* action is still
    # permitted, not what else the caller could do if they asked.
    capabilities = resolve(access, [spec])
    if not capabilities.allows(spec.name):
        # Access changed between the question and the answer. Rare, and exactly
        # the case that makes re-resolving worth the extra call.
        reason = capabilities.refusal_for(spec.name)
        logger.info("Confirmation of %s refused: caller no longer allowed", spec.name)
        return ToolResult(
            Status.DENIED,
            text=reason or 'You no longer have permission to do this.',
            service=spec.service, mutating=spec.mutating,
        )

    arguments = dict(interaction.arguments or {})
    # Only declared fields, already coerced. The stored arguments win on any
    # collision: a field the card asked for cannot overwrite the employee or the
    # dates the card was built from.
    for key, value in (extra or {}).items():
        arguments.setdefault(key, value)
    # When the choice *is* the answer -- which leave type, which request -- the
    # picked option is recorded under the name the next stage reads it by.
    if interaction.option_argument:
        arguments[interaction.option_argument] = option.id
    # The chosen option is also passed raw, for a tool whose card offers more
    # than one verb: bulk approve and bulk reject are one tool and one card.
    arguments['_option'] = option.id
    # A checkbox list's answer is the ticks, not the button. Kept out of the
    # field machinery because it is the response itself rather than a value
    # alongside it, and because no other kind has a list-shaped answer.
    if card.kind in Kind.MULTIPLE:
        arguments['selected'] = list(selected_ids(option, values))

    context = _context_for(user, user_token, interaction, access)
    scoped, _note, problem = _apply_scope(spec, arguments, context, capabilities)
    if problem:
        return refused(problem, service=spec.service, mutating=spec.mutating)

    # A PREVIEW stage asks the next question instead of writing. It runs the
    # preview, which cannot write by definition, so a chain of these is no more
    # dangerous than the single card it replaces -- and only the final COMMIT
    # card, the one whose facts the user actually read, reaches the handler.
    runner = spec.preview if interaction.stage == Stage.PREVIEW else spec.handler

    try:
        result = runner(arguments, scoped)
    except ServiceError as exc:
        status_code = exc.status_code or 0
        if 400 <= status_code < 500 and status_code != 429:
            # HRM refused it *and said why*, and the why is written for a
            # person: "Leave Policy no longer active", "You are not eligible
            # for this leave policy", "Cannot take special leave, as other
            # leave is available". Those are the rules of the leave module
            # talking, and they are the whole answer to the user's question.
            #
            # Swallowing them into a generic failure -- which is what happened
            # before -- is its own kind of dishonesty: the user is told it did
            # not work, is told nothing about what to do instead, and the one
            # system that knew has already said so. It also matters most in
            # exactly the case this cannot check for itself: a card is good for
            # half an hour, and a policy deactivated in between produces a
            # perfectly reasonable-looking confirmation that can no longer be
            # honoured.
            #
            # Only 4xx. A 5xx message is an internal failure, not a rule.
            logger.info(
                "HRM refused confirmed write %s: %s", spec.name, exc.message,
            )
            return refused(_refusal_note(exc.message, spec.service),
                           service=spec.service, mutating=spec.mutating)
        logger.warning("Confirmed write %s failed: %s", spec.name, exc)
        verified = _verify_ambiguous_write(spec, runner, arguments, scoped)
        if verified is not None:
            return verified
        return unavailable(
            "That did not go through, and nothing was changed. Please try again "
            "or use the Nexora screen.",
            service=spec.service, mutating=spec.mutating,
        )
    except Exception:
        # A failure here is the worst moment for one, because the user has
        # already been told what would happen. Logged with a traceback, reported
        # as a plain failure, and never as a success.
        logger.exception("Confirmed write %s failed", spec.name)
        verified = _verify_ambiguous_write(spec, runner, arguments, scoped)
        if verified is not None:
            return verified
        return unavailable(
            "That did not go through, and nothing was changed. Please try again "
            "or use the Nexora screen.",
            service=spec.service, mutating=spec.mutating,
        )

    if not isinstance(result, ToolResult):
        logger.error("Tool %s returned %r, not a ToolResult", spec.name, type(result))
        return unavailable(
            "That did not go through, and nothing was changed.",
            service=spec.service, mutating=spec.mutating,
        )

    result.service = result.service or spec.service
    result.mutating = spec.mutating

    # Same rule as the executor's, and for the same reason: a PREVIEW stage
    # asks the next question, it does not write, so a non-PROPOSED result from
    # one must not be able to read as a completed action. Without this, a
    # preview that comes back "this cannot be submitted" after the user picked
    # a leave type would be reported to them as a submission.
    if runner is spec.preview and result.status != Status.PROPOSED:
        result.mutating = False

    return result


def _verify_ambiguous_write(spec, runner, arguments, context):
    """A second look at a write whose own response was lost, not a real
    answer -- a timeout or a 5xx says HRM did not *tell* this process what
    happened, not that nothing did. See ``ToolSpec.verify``'s docstring for
    the contract.

    Only for an actual write attempt: a PREVIEW stage's ``runner`` is
    ``spec.preview``, which never writes by definition (see the docstring on
    :meth:`ToolSpec.preview`), so there is nothing for a verify call to have
    caught -- calling it anyway would mean asking "did this write happen" for
    the one call this module guarantees never does.

    Never raises: a verify handler failing on top of the write it was asked
    about is not a worse outcome to invent, it is the same "we could not
    tell" this exists to answer honestly for."""
    if not spec.mutating or spec.verify is None or runner is not spec.handler:
        return None
    try:
        result = spec.verify(arguments, context)
    except Exception:
        logger.exception("verify() for %s raised while checking an ambiguous write", spec.name)
        return None
    if result is None:
        return None
    if not isinstance(result, ToolResult):
        logger.error("verify() for %s returned %r, not a ToolResult", spec.name, type(result))
        return None
    result.service = result.service or spec.service
    result.mutating = spec.mutating
    return result


def _context_for(user, user_token, interaction, access):
    from .registry import ToolContext

    return ToolContext(
        user=user,
        user_token=user_token,
        conversation_id=str(interaction.conversation_id),
        access=access,
        company_reference_id=getattr(user, 'company_reference_id', None),
    )


def _rebuild_card(interaction):
    """The stored payload, back as an :class:`~agent.interactions.Interaction`.

    Only the parts a response is validated against are rebuilt -- the options
    and the fields. The title and facts were for the user's eyes and are not
    consulted again, and rebuilding them would mean keeping two constructions
    of the same card in step for no benefit.
    """
    from ..interactions import Field, Interaction, Option

    payload = interaction.payload or {}

    options = tuple(
        Option(
            id=str(raw.get('id') or ''),
            label=str(raw.get('label') or ''),
            variant=str(raw.get('variant') or 'neutral'),
        )
        for raw in payload.get('options') or []
        if raw.get('id')
    )
    fields = tuple(
        Field(
            name=str(raw.get('name') or ''),
            label=str(raw.get('label') or raw.get('name') or ''),
            type=str(raw.get('type') or 'text'),
            required=bool(raw.get('required')),
            options=tuple(
                Option(id=str(o.get('id') or ''), label=str(o.get('label') or ''))
                for o in raw.get('options') or []
                if o.get('id')
            ),
            value=raw.get('value'),
        )
        for raw in payload.get('fields') or []
        if raw.get('name')
    )

    if not options:
        # A stored card with no options cannot be answered. Give it the decline
        # that ``Interaction.__post_init__`` would have added, so the row can at
        # least be closed rather than raising on construction.
        options = (Option(DECLINE, 'Not now'),)

    return Interaction(
        kind=str(payload.get('kind') or interaction.kind or 'confirm'),
        title=str(payload.get('title') or ''),
        options=options,
        fields=fields,
        tool_name=interaction.tool_name,
        arguments=dict(interaction.arguments or {}),
        stage=interaction.stage or Stage.COMMIT,
        option_argument=interaction.option_argument or '',
        id=str(interaction.id),
    )


def _settled_message(interaction):
    from conversations.models import PendingInteraction

    if interaction.status == PendingInteraction.Status.ANSWERED:
        return "That one has already been dealt with, so I have not done it twice."
    if interaction.status == PendingInteraction.Status.CANCELLED:
        return "That was declined earlier, so nothing was done."
    if interaction.status == PendingInteraction.Status.SUPERSEDED:
        return "That request was replaced by a newer one, so nothing was done."
    return (
        "That request expired before it was confirmed, so nothing was done. "
        "Ask me again and I will set it up with current figures."
    )


def _outcome_message(result):
    """What to tell the user, written in Python.

    Used verbatim when the model is unreachable. The write has already happened
    by the time this is called, so the narration must not be allowed to fail the
    turn -- a leave request that exists in HRM and a reply that never arrived is
    the worst of both.

    ``for_user`` rather than ``text``, because "verbatim" is the whole point: a
    handler's instructions to the model are addressed to somebody who is not in
    the room on this path, and printing them shows the user a sentence about
    themselves in the third person.
    """
    if result.status == Status.OK:
        return result.for_user or 'Done.'
    if result.status == Status.DENIED:
        return result.for_user or 'You do not have permission to do that, so nothing was changed.'
    return result.for_user or 'That did not go through, and nothing was changed.'


#: What HRM says when it has no reason to give.
#:
#: ``system_manager/utils/error_handler.py`` turns any uncaught exception into
#: a sentence, and for the ones that are not the leave module's own rules the
#: sentence describes HRM's internals: a ``DoesNotExist`` anywhere in the call
#: becomes "Requested object was not found." Repeating that to somebody who
#: asked for two days off tells them nothing, and it is the kind of blank a
#: model fills in for itself -- the one that produced "the system doesn't allow
#: me to make changes without a leave management tool", which is not true of
#: this assistant and was invented to explain a sentence that explained nothing.
_UNINFORMATIVE = (
    'requested object was not found',
    'related object does not exist',
    'duplicate value not allowed',
    'a required field is missing',
    'you do not have permission to perform this action',
)


def _refusal_note(message, service='hrm'):
    """What to tell the user when the far side refused the write.

    **Wording, not instructions.** Everything here can be shown to a person
    unchanged, and sometimes is: :func:`_outcome_message` hands this straight
    to the reader when the model cannot be reached, because a write that has
    already been decided must not depend on a language model to be reported.
    An earlier version of this put the *directions* here -- "tell them it did
    not go through", "do NOT guess at a cause" -- which meant the fallback
    path read the stage directions out to the user, and the model, told by
    :func:`agent.prompts.outcome_message` to answer "using the wording below",
    found no wording to use. What belongs to the model belongs in that
    function, once, and what belongs to the user belongs here.

    Two cases. When HRM gave a *rule* -- "Leave Policy no longer active",
    "Cannot take special leave, as other leave is available" -- that rule is
    the whole answer and it is repeated. When it gave one of its generic
    internal sentences there is no reason to pass on, and saying so plainly
    beats dressing up an error code as an explanation.
    """
    reason = _sentence(message, service)
    if reason.rstrip('.').strip().lower() in _UNINFORMATIVE:
        # Only HRM's writes here are leave; an ERP refusal that pointed at the
        # leave screen sent somebody creating a BOQ line to the wrong module.
        where = 'The leave screen' if service == 'hrm' else 'The matching screen'
        return (
            f"It did not go through, and nothing was changed. {where} "
            f"in Nexora is the quickest way to try again."
        )
    return f"{reason} Nothing was changed."


def _sentence(message, service='hrm'):
    """HRM's refusal, as one sentence fit to repeat.

    HRM's leave module raises ``ValidationError`` with human text already --
    "Leave Policy no longer active" -- so this only tidies: trims, takes the
    first line (``flatten_error`` joins several with newlines when a serialiser
    reports more than one), caps the length so a stack-shaped message cannot
    become the reply, and ends the sentence.

    Deliberately *not* rewritten or paraphrased. The leave module's wording is
    the authority on why a leave request was refused, and a friendlier sentence
    invented here would be this service inventing a reason again.
    """
    text = str(message or '').strip().split('\n')[0].strip()
    if not text or len(text) > 300:
        return f'{str(service or "hrm").upper()} would not accept that.'
    return text if text.endswith(('.', '!', '?')) else text + '.'
