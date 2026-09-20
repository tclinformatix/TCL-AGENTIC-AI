"""Background work that keeps the gateway honest."""
import logging

from celery import shared_task

from .circuit import CircuitBreaker
from .erp import erp
from .hrm import hrm

logger = logging.getLogger('nexora_ai.gateway')

_CLIENTS = {'hrm': hrm, 'erp': erp}


@shared_task(name='service_gateway.tasks.probe_services')
def probe_services():
    """Ask each sibling whether it is alive, and log the answer.

    Deliberately *not* a breaker reset. A probe runs in the beat worker's
    process, and breaker state is per process (see circuit.py), so a successful
    probe here says nothing about the web process serving requests. What this
    gives is the operational signal -- a line in gateway.log the moment HRM
    goes away, rather than an inference from a pile of user-facing failures.
    """
    results = {}
    for name, client in _CLIENTS.items():
        try:
            client.get('/api/health/', timeout=5)
            results[name] = 'ok'
        except Exception as exc:
            results[name] = f'unreachable: {exc}'
            logger.warning("Health probe for %s failed: %s", name, exc)
    return results


@shared_task(name='service_gateway.tasks.reset_breakers')
def reset_breakers():
    """Clear every breaker in this process. For manual recovery only."""
    CircuitBreaker.reset_all()
    return 'reset'
