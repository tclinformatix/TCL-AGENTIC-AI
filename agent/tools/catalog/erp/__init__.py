"""Project management, BOQ and budgeting — the ERP side of the catalogue.

Every module here is imported by `agent.tools.catalog`, which is the only thing
that makes a tool exist: `register_tool` runs at import, and a module nobody
imports is an ability the assistant silently does not have.
"""
