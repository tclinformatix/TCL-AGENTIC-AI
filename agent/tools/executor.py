"""Running one tool call, for one person.

Everything between the model saying "call this" and a handler running. Six
checks, in this order, and the order is the design:

1. **Does the tool exist?** A model inventing a tool name is not an error
   condition, it is Tuesday. It gets a result saying so, and the loop gives it
   back, so the turn ends with the assistant saying what it cannot do rather
   than with a stack trace or, worse, with the model deciding to describe what
   the tool *would* have returned.

2. **May this person use it?** Checked against the same
   :class:`~agent.capabilities.Capabilities` that decided what to offer. This
   looks redundant and is not: a conversation carries tool names from earlier
   turns, access changes between turns, and the model is perfectly capable of
   reading a name out of its own history and calling it. HRM checks again and
   is the authority; this check exists so the user gets a sentence rather than
   a 403.

3. **Are the arguments coherent?** Unknown properties dropped, required ones
   enforced, types coerced. A small model produces ``{"year": "this year"}``
   often enough that treating it as an exception rather than an input is a
   decision to be unreliable.

4. **Is the scope narrowed?** For a ``Scope.LOCATION`` tool the location filter
   is *replaced* with the caller's permitted locations -- never merely checked.
   This is the check that carries the most weight, for a reason worth spelling
   out: HRM's endpoints are not uniformly self-scoping. ``attendance-records/
   analytics`` returns the whole company when no ``location_id`` is passed,
   because the frontend always passes one. A tool that let the model choose
   would be a supported way to read every site in the company. So the executor
   fills it in, and a location the caller may not see is refused by name.

5. **Does this write need asking about first?** A ``mutating`` tool declaring
   ``Confirm.ALWAYS`` does not run its handler here at all. It runs its
   *preview*, which returns a card and a ``PROPOSED`` result, and the write
   waits for a click that arrives through :mod:`agent.tools.confirmed`.

   This check sits after cleaning and scoping on purpose: the arguments stored
   on the card are the ones that were just validated and narrowed, so the click
   executes what was checked rather than what the model typed. A model that
   asks to apply leave for somebody else has already had that argument dropped
   by check 3 before the card exists.

6. **Then, and only then, the handler runs** -- with the caller's token, so HRM
   and ERP apply that person's permissions to the same request they would have
   applied to the person clicking the button.

Whatever happens, a :class:`~agent.tools.results.ToolResult` comes back. A
handler that raises produces ``UNAVAILABLE``, never a silent success and never
an exception escaping into the generation. The ledger records the outcome, and
:mod:`agent.grounding` will not let the reply claim more than the ledger holds.
"""
import logging

from service_gateway.client import ServiceError, ServiceUnavailable

from .registry import Confirm, Scope, get_tool
from .results import Status, ToolResult, invalid, refused, unavailable

logger = logging.getLogger('nexora_ai.agent')

#: Properties the runtime fills in itself. A model that sets one is ignored
#: rather than obeyed -- these are the scope controls, and letting an argument
#: widen them is the whole thing this module exists to prevent.
RESERVED_ARGUMENTS = frozenset({'location_ids', 'company_ids', 'employee_id', 'user_id'})


def _backend_reason(exc):
    """The far side's own explanation of a 4xx, or ``''`` when it gave none."""
    message = str(getattr(exc, 'message', '') or '').strip().split('\n')[0].strip()
    if not message or message.lower().startswith('request failed with status'):
        return ''
    if len(message) > 300:
        message = message[:300].rstrip() + '…'
    return message if message.endswith(('.', '!', '?', '…')) else message + '.'


def execute(call, capabilities, context, budget):
    """Run one tool call and return its :class:`ToolResult`.

    ``call`` is ``{'name': str, 'arguments': dict}`` as normalised by the
    provider layer.
    """
    name = (call.get('name') or '').strip()
    arguments = call.get('arguments')
    if not isinstance(arguments, dict):
        arguments = {}

    spec = get_tool(name)
    if spec is None:
        # Named something that does not exist. Say so flatly: the model needs
        # to understand that the ability is absent, not that the call failed.
        known = ', '.join(capabilities.names) or 'none'
        return invalid(
            f"There is no tool called {name!r}. You have no ability to do this. "
            f"Tell the user plainly that you cannot, and do not describe what "
            f"the result would have been. Tools you do have: {known}."
        )

    # A meta tool is never in `capabilities.allowed` by design (see
    # ToolSpec.meta) -- `capabilities.allows` would always say no, and it
    # would be wrong to. Nothing else here needs the distinction: a meta
    # tool has no `requires`, is never `mutating`, and reaches no service.
    if not spec.meta and not capabilities.allows(name):
        reason = capabilities.refusal_for(name)
        _, missing = capabilities.denied_spec(name)
        return ToolResult(
            Status.DENIED,
            text=(reason or f"The user may not use {name}.") +
                 " Tell the user this, in your own words. Do not attempt it another way.",
            service=spec.service,
            mutating=spec.mutating,
            missing_permissions=tuple(missing),
        )

    if spec.mutating and not _write_permitted(spec, budget):
        return refused(
            f"Writing to {spec.service.upper()} is not enabled. Tell the user you "
            f"cannot make this change and point them at the relevant Nexora screen.",
            service=spec.service, mutating=True,
        )

    cleaned, problem = _clean_arguments(spec, arguments, _scope_keys(spec))
    if problem:
        return invalid(problem, service=spec.service, mutating=spec.mutating)

    context = _replace_context(context, budget=budget)
    scoped_context, scope_note, scope_problem = _apply_scope(spec, cleaned, context, capabilities)
    if scope_problem:
        return refused(scope_problem, service=spec.service, mutating=spec.mutating)

    # Check six, and the one the whole two-phase design rests on: a write that
    # needs confirmation never reaches its handler from here. It runs its
    # preview, which produces a card, and the write waits for a click.
    #
    # Note where this sits -- *after* argument cleaning and scoping. The
    # arguments stored on the card are therefore the validated, scope-applied
    # ones, so what runs on the click is exactly what was checked when the card
    # was built, not what the model originally typed.
    runner = spec.handler
    if spec.mutating and spec.confirm == Confirm.ALWAYS:
        runner = spec.preview

    try:
        result = runner(cleaned, scoped_context)
    except ServiceUnavailable as exc:
        logger.warning("Tool %s: %s is unreachable: %s", name, spec.service, exc)
        return unavailable(
            f"{spec.service.upper()} could not be reached, so this could not be "
            f"looked up. Tell the user the system is not responding right now. "
            f"Do not answer from memory.",
            service=spec.service, mutating=spec.mutating,
        )
    except ServiceError as exc:
        # A 4xx from the far side. Most often a permission the local check did
        # not model, which is exactly the case where the far side is right and
        # this service is wrong -- so it is reported as their answer, not ours.
        logger.info("Tool %s refused by %s: %s", name, spec.service, exc)
        if exc.status_code in (401, 403):
            return ToolResult(
                Status.DENIED,
                text=(f"{spec.service.upper()} refused this for the user's account. "
                      f"Tell them they do not have access to this, and suggest they "
                      f"ask their Nexora administrator."),
                service=spec.service, mutating=spec.mutating,
            )
        # Any other 4xx is the far side rejecting the request and, usually,
        # saying why -- a missing filter, a record that is not there, a rule of
        # the module. That reason is the answer; without it the model can only
        # say "it did not work", and the user cannot fix what they asked.
        reason = _backend_reason(exc)
        if reason:
            return invalid(
                f"{spec.service.upper()} did not accept this request: {reason} "
                f"Nothing was changed. Correct the request if the reason shows "
                f"how; otherwise tell the user this reason in plain words.",
                service=spec.service, mutating=spec.mutating,
            )
        return unavailable(
            f"{spec.service.upper()} could not complete this request. Tell the user "
            f"it did not work and that nothing was changed.",
            service=spec.service, mutating=spec.mutating,
        )
    except Exception:
        # A bug in a handler must not become a fabricated answer. Logged with a
        # traceback here, reported to the model as an outright failure.
        logger.exception("Tool %s raised", name)
        return unavailable(
            "This could not be completed because of an internal error. Tell the "
            "user it failed and that nothing was changed.",
            service=spec.service, mutating=spec.mutating,
        )

    if not isinstance(result, ToolResult):
        # A handler returning raw data is a programming error, and the safe
        # reading is not to treat it as a success.
        logger.error("Tool %s returned %r, not a ToolResult", name, type(result))
        return unavailable(
            "This could not be completed. Tell the user it failed.",
            service=spec.service, mutating=spec.mutating,
        )

    result.service = result.service or spec.service
    result.mutating = spec.mutating

    # A preview did not write, whatever it returned.
    #
    # This is not defensive tidying -- it closes a real hole. `performed_write`
    # is `mutating and status == OK`, and a preview returns OK on a perfectly
    # ordinary path: apply_for_leave reports "this cannot be submitted, it
    # overlaps an existing request" as an OK finding, because it *is* a finding.
    # Left as mutating, that lands in the ledger as a completed write, and
    # ClaimGate would then let the model say "I've applied your leave" off the
    # back of a preview that said the exact opposite.
    #
    # PROPOSED results keep mutating=True and are still not writes -- their
    # status is what disqualifies them -- so the flag stays meaningful for
    # "this tool is the kind that writes".
    if runner is spec.preview and result.status != Status.PROPOSED:
        result.mutating = False

    if scope_note and not result.scope_note:
        result.scope_note = scope_note

    if result.status == Status.PROPOSED:
        if result.interaction is None:
            # A preview that returns PROPOSED with no card leaves the user with
            # nothing to click and the assistant announcing a question nobody
            # was asked. Reported as a failure rather than passed on, because
            # the alternative is a turn that says "confirm below" below nothing.
            logger.error("Tool %s proposed without an interaction", name)
            return unavailable(
                "This could not be set up. Tell the user it failed and that "
                "nothing was changed.",
                service=spec.service, mutating=spec.mutating,
            )
        # The handler wrote the card; the executor binds the action.
        #
        # The arguments are the preview's when it set any, and the validated
        # ones only when it did not. That split is the important part, and it
        # was briefly the other way round -- the executor overwrote whatever
        # the preview had stored -- which broke every write that needed
        # resolving before it could run.
        #
        # The reason the preview wins is that it is the half that did the
        # looking up. `apply_for_leave` takes a leave *type* from the model
        # ("casual") and deliberately has no `leave_policy_id` in its schema,
        # because a model must never choose a policy id. The preview resolves
        # the name against HRM's own eligible-policy list and stores the id it
        # found. Replacing that with the cleaned call put the model's
        # `{'leave_type': 'casual'}` on the card and dropped the id, so the
        # click POSTed `leave_policy: None` and HRM answered "Requested object
        # was not found" -- a card that previewed correctly and could never be
        # submitted.
        #
        # Nothing is given up by trusting it. A preview is this service's own
        # Python, not model output; it ran on arguments that were already
        # cleaned and scoped; and `execute_confirmed` re-resolves capabilities
        # and re-applies scope against a fresh snapshot before the handler sees
        # any of it. The untrusted party is the model, and the model's call
        # reaches the card only through a preview that chose to pass it on.
        result.interaction.tool_name = spec.name
        if not result.interaction.arguments:
            # A card that asks which one -- a leave type, a request to cancel --
            # resolves nothing itself and carries the call forward instead.
            result.interaction.arguments = dict(cleaned)

    return result


def _write_permitted(spec, budget):
    """May this write be offered at all, at this tier?

    A confirmed write asks ``allow_proposals``; an unconfirmed one asks
    ``allow_direct_writes``. They are different questions and were briefly the
    same flag, which is what stopped a small model from so much as offering to
    apply for leave.
    """
    if spec.confirm == Confirm.ALWAYS:
        return getattr(budget, 'allow_proposals', False)
    return getattr(budget, 'allow_direct_writes', False)


# -- arguments ---------------------------------------------------------------

#: Argument names :func:`_apply_scope` consumes. Kept through argument
#: cleaning even when a spec's schema does not declare them, because dropping
#: one fails *open*: the narrowing the caller asked for silently does not
#: happen and the tool answers about every location instead of the one named.
#: A wider answer than was asked for is the one failure mode here that a person
#: cannot see in the reply.
SCOPE_ARGUMENTS = ('location', 'location_name')


def _scope_keys(spec):
    return SCOPE_ARGUMENTS if spec.scope == Scope.LOCATION else ()


def _clean_arguments(spec, arguments, keep=()):
    """Keep what the schema declares, coerce what can be coerced.

    Returns ``(cleaned, problem)``. ``problem`` is a sentence for the model,
    not an exception: a malformed call is a thing to tell the model about so it
    can try again or give up honestly, not a thing to crash the turn over.
    """
    schema = spec.parameters or {}
    properties = schema.get('properties') or {}
    required = schema.get('required') or []

    cleaned = {}
    for key, value in arguments.items():
        if key in keep and key not in properties:
            cleaned[key] = str(value).strip()
            continue
        if key in RESERVED_ARGUMENTS or key not in properties:
            # Silently dropped rather than rejected. Small models decorate
            # calls with invented arguments constantly, and failing the call
            # over one would make the assistant unusable on exactly the tier
            # that needs the most help.
            continue
        coerced, ok = _coerce(properties[key], value)
        if ok:
            cleaned[key] = coerced

    missing = [key for key in required if key not in cleaned]
    if missing:
        return cleaned, (
            f"Missing required argument(s): {', '.join(missing)}. "
            f"Ask the user for what is missing, or call the tool again with it."
        )

    return cleaned, None


def _coerce(schema, value):
    """Best-effort type coercion. ``(value, ok)``."""
    expected = schema.get('type')

    if expected == 'integer':
        try:
            return int(str(value).strip()), True
        except (TypeError, ValueError):
            return None, False

    if expected == 'number':
        try:
            return float(str(value).strip()), True
        except (TypeError, ValueError):
            return None, False

    if expected == 'boolean':
        if isinstance(value, bool):
            return value, True
        return str(value).strip().lower() in ('true', 'yes', '1'), True

    if expected == 'string':
        text = str(value).strip()
        enum = schema.get('enum')
        if enum and text not in enum:
            # A near-miss is worth recovering: models write "Approved" for
            # "approved" and "Sick Leave" for "sick".
            lowered = {str(option).lower(): option for option in enum}
            if text.lower() in lowered:
                return lowered[text.lower()], True
            return None, False
        return text, True

    return value, True


# -- scope -------------------------------------------------------------------

def _apply_scope(spec, arguments, context, capabilities):
    """Narrow this call to what the caller may see.

    Returns ``(context, scope_note, problem)``. The context is replaced rather
    than mutated so a handler cannot carry scope from one call into the next.
    """
    access = capabilities.access
    company_id = getattr(context, 'company_reference_id', None)

    if spec.scope in (Scope.SELF, Scope.REFERENCE):
        # Self-service endpoints answer about ``request.user`` and take no
        # subject argument; reference data is the same for everyone in a
        # company. Nothing here can be widened.
        return context, '', None

    if spec.scope == Scope.COMPANY:
        if not access.is_superuser and company_id and str(company_id) not in {
            str(i) for i in access.company_ids
        }:
            return context, '', (
                "The user does not have access to this company's data. Tell them so."
            )
        return context, access.company_name(company_id) if company_id else '', None

    # Scope.LOCATION.
    permitted = access.locations_in(company_id)
    if not permitted and not access.is_superuser:
        # Should be unreachable -- capabilities.resolve() denies location tools
        # to someone with no locations -- but a scope rule that relies on
        # another module having run is a rule with a hole in it.
        return context, '', (
            "The user has no location access, so there is nothing to report. Tell them "
            "their account is not assigned to any location."
        )

    asked_for = arguments.pop('location', None) or arguments.pop('location_name', None)
    if asked_for:
        matched = [
            loc for loc in permitted
            if str(asked_for).strip().lower() in (loc.get('name') or '').lower()
        ]
        if not matched:
            # Named by the user, and either it does not exist or they may not
            # see it. Those are deliberately answered the same way: confirming
            # that a site exists but is off-limits is itself information about
            # the company's structure.
            names = ', '.join(loc.get('name') or str(loc['id']) for loc in permitted)
            return context, '', (
                f"There is no location called {asked_for!r} that the user has access to. "
                f"Tell them which locations they can see: {names}."
            )
        permitted = matched

    location_ids = tuple(loc['id'] for loc in permitted)
    names = [loc.get('name') or str(loc['id']) for loc in permitted]

    scoped = _replace_context(context, location_ids=location_ids)
    note = names[0] if len(names) == 1 else f"{', '.join(names[:3])}" + (
        f" and {len(names) - 3} more" if len(names) > 3 else ''
    )
    return scoped, note, None


def _replace_context(context, **changes):
    """A shallow copy of the context with fields replaced.

    ``ToolContext`` is a plain dataclass rather than a frozen one because
    handlers read it heavily, so this does the copying explicitly instead of
    relying on ``dataclasses.replace`` and a frozen declaration that would make
    every handler signature noisier.
    """
    from copy import copy

    clone = copy(context)
    for key, value in changes.items():
        setattr(clone, key, value)
    return clone
