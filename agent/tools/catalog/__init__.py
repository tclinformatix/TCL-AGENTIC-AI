"""The abilities themselves.

One module per area of the product, all imported here, because importing this
package *is* the registration: :func:`agent.tools.registry.register_tool` runs at
import time and :func:`agent.tools.load_catalog` imports this at app-ready. A
tool in a module nobody imports is a tool that silently does not exist, which is
the one failure this arrangement has -- so new modules go in the list below and
nowhere else.

Each handler does the same four things, and the third is the one that matters
most on a small model:

1. Call HRM or ERP **with the caller's token**, so the far side applies that
   person's permissions to the same request it would have applied had they
   clicked the button.
2. Interpret the response into one :class:`~agent.tools.results.ToolResult`,
   keeping "nothing found" and "could not look" apart.
3. **Format and summarise in Python.** The model receives a short, already
   totalled, already sorted piece of text -- not a JSON payload. This is worth
   being explicit about, because handing the raw body to the model is the
   obvious thing to do and it is wrong twice over: a nested JSON body is
   hundreds of tokens of braces and keys that a 3B model spends its attention
   parsing instead of answering, and a model asked to add up a column will
   sometimes get it wrong. Python does not get it wrong, and it costs nothing.
4. Say what the answer covers, when it covers less than the question implied.

A tool that writes does a fifth thing: it declares a ``preview`` and does its
work in two phases. See :mod:`agent.tools.registry` for the contract and
:mod:`agent.tools.confirmed` for what a click actually runs.

The permission pairs in ``requires`` are HRM's own, copied from the
``@require_permission`` decorators that guard the endpoints being called. They
are not approximations: if they drift from HRM's decorators, this service starts
offering tools that the far side then refuses, and the user gets a confusing
"I can do this" followed by "it did not work".

The pairs in an ERP tool's ``requires`` come from ERP's own
``@require_hrm_permission`` decorators in the same way -- ``('boq-items',
'view')``, ``('budget-management', 'create')``. ERP publishes them to HRM with
``manage.py export_permission_registry``, so they already exist there and no
reconcile run is needed to add a tool that rides on one.

Importing a module is what makes its tools exist: ``register_tool`` runs at
import time, and ``agent.apps.AgentConfig.ready`` imports this package at
process start. **A module left out of the list below is an ability the
assistant silently does not have** -- no error, no log line, just a tool the
model is never offered and a user told it cannot be done.
"""
from . import (attendance, datasets, discovery, documents, leave_approval,  # noqa: F401
               leave_hr, leave_self, locations, reports)
from .erp import (analytics, boq, boq_import, budget_build, budget_items,  # noqa: F401
                  budgets, catalogue, create, fix_rows, inventory, ledger,
                  projects)

__all__ = [
    'attendance', 'datasets', 'discovery', 'documents', 'locations', 'leave_approval', 'leave_hr', 'leave_self',
    'reports', 'analytics', 'boq', 'boq_import', 'budget_build', 'budget_items',
    'budgets', 'catalogue', 'create', 'inventory', 'ledger',
    'projects',
]
