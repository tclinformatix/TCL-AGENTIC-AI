"""The agent's abilities.

Importing this package registers the catalogue. ``agent/apps.py`` imports it
once at startup, which is what makes a tool exist -- a spec in a module nobody
imports is a tool the model will never be offered and nobody will notice is
missing.
"""
from .registry import (  # noqa: F401
    Scope,
    ToolContext,
    ToolSpec,
    all_specs,
    available_tools,
    get_tool,
    register_tool,
    tool_definitions,
)
from .results import ToolResult  # noqa: F401

__all__ = [
    'Scope',
    'ToolContext',
    'ToolResult',
    'ToolSpec',
    'all_specs',
    'available_tools',
    'get_tool',
    'load_catalog',
    'register_tool',
    'tool_definitions',
]


def load_catalog():
    """Import the catalogue, once.

    Deferred behind a function rather than imported at the top of this module
    because the handlers import :mod:`service_gateway`, which reads settings --
    and this package is imported by things that run before Django is ready.
    """
    from . import catalog  # noqa: F401
