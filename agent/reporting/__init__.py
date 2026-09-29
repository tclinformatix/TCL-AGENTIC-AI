"""Phase 7: reports and delivery.

``export_report`` (:mod:`agent.tools.catalog.reports`) is the only thing
here so far. It never generates a file -- see :mod:`agent.reporting.registry`
for why -- so there is no rendering pipeline to speak of yet, just the
registry that maps a report the model can name to the permission it needs
and the page it lives on.
"""
