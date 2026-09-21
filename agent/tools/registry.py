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

**A tool declares whether it writes.** ``mutating=True`` is never executed off
the model's own initiative. Deciding this per tool at declaration time is the
difference between a system that cannot act without consent and one where every
new tool is a fresh opportunity to forget.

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

    #: Words that mean somebody is asking for this. Used by the deterministic
    #: router to narrow the catalogue before the model sees it -- see
    #: :mod:`agent.tools.router`. Not a permission mechanism and not shown to
    #: anyone; getting them wrong costs relevance, never safety.
    triggers: tuple = ()

    #: What to tell the user when they ask for this and do not hold it. A
    #: default is generated from ``summary`` when this is empty; write one
    #: where "ask your HR administrator" is not the right next step.
    denied_hint: str = ''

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


_REGISTRY = {}


def register_tool(spec):
    if spec.name in _REGISTRY:
        raise RuntimeError(f"Two tools registered under the name {spec.name!r}")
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
