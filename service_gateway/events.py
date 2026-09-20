"""Handlers for events HRM and ERP push to this service.

The registry exists so that adding a reaction to something happening elsewhere
in the suite is one decorated function, rather than another endpoint with
another copy of the signature check.

An unhandled event type is acknowledged, not refused. A sibling service that
got a 400 for an event we simply do not care about would retry it, dead-letter
it, and eventually page someone -- over a message that was never addressed to
us in the first place.
"""
import logging

logger = logging.getLogger('nexora_ai.gateway')

_HANDLERS = {}


def handler(event_type):
    """Register a function as the handler for one event type."""
    def decorate(func):
        if event_type in _HANDLERS:
            raise RuntimeError(f"Two handlers registered for event {event_type!r}")
        _HANDLERS[event_type] = func
        return func
    return decorate


def dispatch(event_type, payload, source_service):
    """Run the handler for an event.

    Returns ``True`` if something handled it, ``False`` if nothing is
    registered. Exceptions propagate: a handler that fails should produce a 500
    so the sender retries, rather than a silent acknowledgment of work that did
    not happen.
    """
    func = _HANDLERS.get(event_type)
    if func is None:
        logger.info("No handler for event %r from %s", event_type, source_service)
        return False
    logger.info("Handling event %r from %s", event_type, source_service)
    func(payload, source_service)
    return True


def registered_events():
    return sorted(_HANDLERS)
