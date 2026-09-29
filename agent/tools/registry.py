"""What the assistant can actually do, declared.

This is the contract every ability signs, and it is written to make four
mistakes unavailable rather than merely discouraged. Each of them has a cost
that is paid by a user, not by a developer, which is why they are enforced by
the shape of a declaration rather than by a code review.

**A tool declares the permission it needs, and the declaration is the check.**
``requires`` is a tuple of ``(feature, action)`` pairs in HRM's own vocabulary —
the same pairs HRM's ``@require_permission`` decorators name. A tool whose
requirement the caller does not hold is never offered to the model, so the model
cannot try; and if a model asks for it anyway (a name it invented, a tool from
earlier in the conversation the person has since lost access to) the executor
refuses before anything leaves this process. HRM checks again and is the real
authority. This check exists so the *user* gets a sentence explaining what they
lack, instead of an opaque 403 rendered as "something went wrong".

**A tool declares its data scope, and the runtime fills it in.** A tool marked
``Scope.LOCATION`` has its location filter supplied from the caller's access
snapshot — by the executor, in Python, never by the model. This is not
belt-and-braces: HRM's endpoints are not uniformly self-scoping.
``attendance-records/analytics``, for instance, returns the whole company when
no ``location_id`` is passed, because the frontend always passes one. A tool
that let the model choose the location would be a way to read every site in the
company by asking politely, and it would look like a feature working correctly.

**A tool declares whether it writes, and how consent is obtained.**
``mutating=True`` is never executed off the model's own initiative. Deciding
this per tool at declaration time is the difference between a system that cannot
act without consent and one where every new tool is a fresh opportunity to
forget.

A mutating tool declares ``confirm=Confirm.ALWAYS`` (the default) and supplies a
``preview``. It then runs in two phases, and the model is only present for the
first:

1. The model calls the tool. The executor runs ``preview``, which returns a
   :class:`~agent.interactions.Interaction` -- a card describing exactly what
   would happen -- and a ``PROPOSED`` result. **Nothing has been written.**
2. The user clicks. That goes to a dedicated endpoint which loads the stored
   arguments and runs ``handler`` directly. No model, no routing, no
   re-interpretation of the conversation.

The consequence is worth stating, because it is the reason the design is shaped
this way: the *model* cannot cause a write, at any tier, with any prompt. It can
only cause a question to be asked. That is why ``agent.budget`` lets a
three-billion-parameter model offer leave applications at all -- the thing being
trusted to a small model is not the write, it is the wording of the question.
``confirm=Confirm.NEVER`` exists for a write that genuinely needs no consent;
nothing declares it today, and it still answers to the tier ceiling.

**A tool declares what it is for, in the user's words.** ``summary`` is a short
sentence a person would recognise; it is what the assistant is told it can do,
and what it says when refusing something adjacent. An assistant that can only
say "I cannot do that" is useless; one that says "I can show you your leave
balance and your pending approvals, but I cannot submit a request" is not.

Every tool runs **as the person**, never as the service: the handler receives
their token and passes it to :mod:`service_gateway`, so HRM and ERP apply that
person's permissions. The signature makes the token the obvious thing to use
and a service-wide call the awkward one.
"""
from dataclasses import dataclass, field


class Scope:
    """How far a tool's data reaches, and therefore what must be filtered.

    ``SELF``
        The caller's own record. HRM's self-service endpoints already answer
        only about ``request.user``, so there is nothing to filter and nothing
        that can be widened by an argument.

    ``LOCATION``
        Data about other people, at sites. The executor supplies the location
        filter from the access snapshot, and an explicit location the caller
        may not see is refused rather than quietly dropped.

    ``COMPANY``
        Company-wide data with no location dimension. Constrained to the
        companies in the snapshot.

    ``REFERENCE``
        Policy, leave types, holidays -- the same for everyone in a company and
        not about any person. Nothing to scope.
    """

    SELF = 'self'
    LOCATION = 'location'
    COMPANY = 'company'
    REFERENCE = 'reference'


class Confirm:
    """Whether a write needs the user to say yes first.

    ``ALWAYS``
        The default for anything mutating. The model's call produces a card;
        only a click produces a write.

    ``NEVER``
        The write runs on the model's say-so. Nothing declares this, and a tool
        that wants it still has to get past ``budget.allow_direct_writes``,
        which is ``False`` at every tier. It exists so that "no confirmation" is
        something a tool must state out loud rather than something it gets by
        omitting a field.
    """

    ALWAYS = 'always'
    NEVER = 'never'


@dataclass(frozen=True)
class ToolSpec:
    """One ability, as declared to the model and as executed here."""

    name: str
    #: What the model reads when choosing. Written as an instruction about when
    #: to use this tool, not as prose about what it returns -- a small model
    #: picks on this string alone.
    description: str
    #: JSON Schema for the arguments. Keep it small: every property is tokens
    #: on every turn the tool is offered, and an optional argument a small model
    #: does not understand is an argument it will fill with nonsense.
    parameters: dict
    #: ``handler(arguments: dict, context: ToolContext) -> ToolResult``
    #:
    #: For a confirmed write this runs **only** from
    #: :mod:`agent.tools.confirmed`, after a click -- never from the model's
    #: call. Write it as though the decision has already been made, because it
    #: has.
    handler: callable

    #: One sentence in the user's language, for the capability block and for
    #: honest refusals. Not shown to the model as the tool description.
    summary: str = ''

    #: Which service this reaches. Used to say "ERP is not answering right now"
    #: rather than "something went wrong", and to skip a whole family of tools
    #: when a circuit breaker is open.
    service: str = 'hrm'

    #: ``(feature, action)`` pairs, in HRM's vocabulary.
    requires: tuple = ()
    #: ``'all'`` (default) or ``'any'``. ``'any'`` is for a tool that HRM
    #: guards with a multi-feature decorator, e.g. ``@require_permission(
    #: ['hr-leave-requests', 'leave-approval'], ['view'])``.
    requires_mode: str = 'all'

    scope: str = Scope.SELF
    mutating: bool = False

    #: How consent is obtained. Only consulted when ``mutating``.
    confirm: str = Confirm.ALWAYS

    #: ``preview(arguments: dict, context: ToolContext) -> ToolResult``
    #:
    #: Builds the card. Required on a ``Confirm.ALWAYS`` tool and unused
    #: otherwise. It may call the far side -- HRM's leave preview endpoint
    #: computes the day count and the resulting balance -- but it must not
    #: write, because it runs off the model's initiative and nothing has been
    #: agreed to yet.
    preview: callable = None

    #: Words that mean somebody is asking for this. Used by the deterministic
    #: router to narrow the catalogue before the model sees it -- see
    #: :mod:`agent.tools.router`. Not a permission mechanism and not shown to
    #: anyone; getting them wrong costs relevance, never safety.
    triggers: tuple = ()

    #: Multi-word phrases that mean this tool and not its neighbours. Scored
    #: above single words, because a catalogue with a dozen leave tools has a
    #: dozen tools matching "leave": what separates them is "who is on",
    #: "apply for", "approve". See :mod:`agent.tools.router`.
    phrases: tuple = ()

    #: What to tell the user when they ask for this and do not hold it. A
    #: default is generated from ``summary`` when this is empty; write one
    #: where "ask your HR administrator" is not the right next step.
    denied_hint: str = ''

    #: Does this tool work on a file the user attached?
    #:
    #: Routing only. A message carrying a document is never small talk and is
    #: usually *about* the document however few words came with it, so tools
    #: that read one are scored up when a file is present -- see
    #: :mod:`agent.tools.router`. Like ``triggers``, getting it wrong costs
    #: relevance and never safety.
    reads_documents: bool = False

    #: Is this a tool *about* the assistant's own abilities, not about HRM or
    #: ERP data? So far, only ``find_capability``
    #: (:mod:`agent.tools.catalog.discovery`).
    #:
    #: A meta tool is deliberately kept out of ``Capabilities.allowed`` --
    #: see :func:`agent.capabilities.resolve` -- because that list is also
    #: "what this person may ask for", read out to them and counted to decide
    #: whether they hold *anything*. A tool with ``requires=()`` that skipped
    #: that exclusion made every caller, including one with no HRM
    #: permissions at all, appear to hold an ability -- which is a real
    #: regression this flag exists to prevent, not a hypothetical one. The
    #: executor still runs it for anyone (see ``execute``'s own check), since
    #: there is nothing to gate: searching what you may already do is not
    #: itself a use of any of it.
    meta: bool = False

    # -- op metadata, for a write whose outcome after a timeout is unknown ---
    #
    # Phase 6 (docs/claude-tasks/ai-request-understanding/architecture.md):
    # today, a 5xx or a timeout on a confirmed write is reported as
    # "that did not go through", which is a guess -- `ServiceClient` never
    # retries a POST precisely because HRM may have applied it before the
    # response was lost, and guessing wrong in either direction is a real
    # failure: telling someone their leave was not submitted when it was
    # means they submit it twice; telling them it was submitted when it
    # was not means a gap nobody catches. All four fields below are optional
    # and additive -- nothing declares them yet, and a mutating tool that
    # does not is reported exactly as it always has been.

    #: What changes, in the user's language -- "creates one leave request",
    #: "marks a payroll run as paid". Not consulted by any code path yet;
    #: recorded on the declaration because it is a property of the write
    #: itself, the same reason ``summary`` lives here rather than beside the
    #: prompt that explains it.
    effects: tuple = ()

    #: ``idempotency_key(arguments: dict) -> str``, or ``None``. A stable
    #: string identifying *this* write -- not this HTTP call -- so a repeat
    #: after a lost response can be told apart from a second, deliberate one.
    #: Only meaningful together with ``verify``; unused otherwise.
    idempotency_key: callable = None

    #: Can a person undo this from Nexora themselves (cancel a submitted
    #: leave request) as opposed to needing an administrator or a database
    #: fix (a payroll run already disbursed)? Informational for now -- see
    #: the module docstring's list of what is not yet built.
    reversible: bool = False

    #: ``verify(arguments: dict, context: ToolContext) -> ToolResult | None``
    #:
    #: Called from :mod:`agent.tools.confirmed` only, and only after a write's
    #: own call came back ambiguous (a timeout, or HRM's own 5xx) -- never on
    #: a clean success or a clean 4xx refusal, both of which already have a
    #: real answer. Its job is to look at whatever record the write would
    #: have produced (an idempotency key, a natural lookup) and say what
    #: actually happened: a completed ``ToolResult`` if it can tell, or
    #: ``None`` if it genuinely cannot -- which keeps today's honest "that did
    #: not go through" wording rather than inventing a status. A tool with no
    #: ``verify`` gets no second look, exactly today's behaviour.
    verify: callable = None

    def definition(self, verbose=True):
        """The tool as the model sees it.

        ``verbose=False`` drops everything after the first paragraph of the
        description. On a small model the usage notes that help a large one are
        noise competing with the instruction that matters.
        """
        description = self.description if verbose else self.description.split('\n\n')[0]
        return {
            'name': self.name,
            'description': description.strip(),
            'parameters': self.parameters,
        }

    def permission_labels(self):
        """``('employee-leave:view',)`` -- for logs and for explaining a refusal."""
        return tuple(f'{feature}:{action}' for feature, action in self.requires)


@dataclass
class ToolContext:
    """Everything a handler needs to act for someone.

    ``user_token`` is the point of this object: it is what makes a tool call
    happen as the person rather than as the service. ``access`` is the second
    point: the handler does not have to remember to scope anything, because the
    executor has already narrowed the arguments against this snapshot before
    the handler runs.
    """

    user: object
    user_token: str
    conversation_id: str
    #: :class:`authentication.access_client.AccessSnapshot`
    access: object = None
    company_reference_id: object = None
    #: Location ids this call may cover, already intersected with the caller's
    #: access. Set by the executor for ``Scope.LOCATION`` tools.
    location_ids: tuple = field(default_factory=tuple)

    #: The tier's ceilings, for a preview that has to size a card:
    #: ``max_interaction_fields`` decides whether to ask one question or four,
    #: ``max_bulk_items`` how long a checkbox list may get. Read-only here --
    #: a handler must never consult it to decide whether it *may* do something,
    #: which is settled before it runs.
    budget: object = None

    #: :class:`~agent.capabilities.Capabilities`, for the one handler that
    #: needs to know the caller's own permitted tool list rather than a
    #: single service's data -- ``find_capability``
    #: (:mod:`agent.tools.catalog.discovery`). ``None`` for every other
    #: handler; not scoped or filtered further here, because a search over
    #: what someone may already use is not itself a use of any of it.
    capabilities: object = None


_REGISTRY = {}


def register_tool(spec):
    if spec.name in _REGISTRY:
        raise RuntimeError(f"Two tools registered under the name {spec.name!r}")

    # Checked at import, which is app-ready, which is process start: a write
    # tool that forgot its preview must not be discoverable by a user asking
    # for it in production. The failure mode it prevents is specific and bad --
    # the executor would find no preview, fall through, and run the write off
    # the model's own initiative, which is the one thing this design exists to
    # make impossible.
    if spec.mutating and spec.confirm == Confirm.ALWAYS and spec.preview is None:
        raise RuntimeError(
            f"{spec.name!r} writes and requires confirmation, but declares no "
            f"preview. Give it one, or declare confirm=Confirm.NEVER and accept "
            f"the tier ceiling."
        )
    if spec.preview is not None and not spec.mutating:
        raise RuntimeError(
            f"{spec.name!r} declares a preview but does not write. A preview is "
            f"the first half of a two-phase write; a read tool should just "
            f"return its answer."
        )

    _REGISTRY[spec.name] = spec
    return spec


def get_tool(name):
    return _REGISTRY.get(name)


def available_tools():
    return sorted(_REGISTRY)


def all_specs():
    return [_REGISTRY[name] for name in available_tools()]


def clear_registry():
    """For tests that register throwaway tools. Never called in production."""
    _REGISTRY.clear()


def tool_definitions(specs, verbose=True):
    """Definitions to hand the model.

    Returns ``None`` rather than ``[]`` when there is nothing to offer: an
    empty ``tools`` array makes some backends behave as though tool use were
    enabled but impossible, which produces worse answers -- and more invented
    ones -- than not mentioning tools at all.
    """
    return [spec.definition(verbose=verbose) for spec in specs] or None
