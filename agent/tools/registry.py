"""Where the agent's abilities will be declared.

Empty of tools on purpose -- the agentic work has not started. What exists is
the shape they must take, because two of the decisions below are much harder to
retrofit than to establish now:

**Every tool declares whether it writes.** A tool with ``mutating=True`` is
never executed off the model's own initiative; the runtime stops and asks the
person first. Deciding that per tool at definition time is the difference
between a system that cannot act without consent and one where each new tool is
an opportunity to forget.

**Every tool runs as the person, never as the service.** A handler receives the
caller's token and passes it to :mod:`service_gateway`, so HRM and ERP apply
that person's permissions. A tool that reached for a service-wide call would be
a way around a permission check, so the handler signature makes the token the
obvious thing to use and the service-wide call the awkward one.
"""
from dataclasses import dataclass, field
from typing import Callable


@dataclass
class ToolSpec:
    """One ability, as declared to the model and as executed here."""

    name: str
    description: str
    #: JSON Schema for the arguments, passed to the model verbatim.
    parameters: dict
    #: ``handler(arguments: dict, context: ToolContext) -> dict``
    handler: Callable
    #: True if calling this changes data in HRM or ERP. See the module docstring.
    mutating: bool = False
    #: Permissions the caller must hold. Checked here as a courtesy so the user
    #: gets a clear refusal; HRM and ERP check again and are the real authority.
    required_permissions: list = field(default_factory=list)

    def definition(self):
        """The tool as the model sees it."""
        return {
            'name': self.name,
            'description': self.description,
            'parameters': self.parameters,
        }


@dataclass
class ToolContext:
    """Everything a handler needs to act for someone.

    ``user_token`` is the point of this object: it is what makes a tool call
    happen as the person rather than as the service.
    """

    user: object
    user_token: str
    conversation_id: str
    company_reference_id: object = None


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


def tool_definitions(names=None):
    """Definitions to hand the model.

    Returns ``None`` rather than ``[]`` when there is nothing to offer: an
    empty ``tools`` array makes some backends behave as if tool use were
    enabled but impossible, which produces worse answers than not mentioning
    tools at all.
    """
    specs = [_REGISTRY[n] for n in (names or available_tools()) if n in _REGISTRY]
    return [spec.definition() for spec in specs] or None
