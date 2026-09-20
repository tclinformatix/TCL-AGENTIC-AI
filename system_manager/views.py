"""Health endpoints.

Two of them, and the split is the point:

``/health/`` is for the load balancer. It answers from this process alone, in
under a millisecond, and says nothing about anyone else -- because a probe that
depends on HRM would take this service out of rotation whenever HRM hiccuped,
turning one service's bad minute into two services' outage.

``/health/mesh/`` is for a human deciding what is wrong. It reaches out, so it
is slow, and it is not something to poll.
"""
from asgiref.sync import async_to_sync
from django.conf import settings
from django.db import connection
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET

from service_gateway.circuit import CircuitBreaker


@require_GET
def health(request):
    """Liveness. Nothing outside this process is consulted."""
    return JsonResponse({
        'status': 'ok',
        'service': settings.SERVICE_NAME,
    })


@require_GET
def readiness(request):
    """Readiness: can this process serve a request at all?

    Only the database, because that is the one dependency without which no
    endpoint here works. Redis is excluded on purpose -- the cache degrades to
    "ask HRM every time", which is slower but correct, and taking the service
    out of rotation over it would be the more expensive failure.
    """
    try:
        with connection.cursor() as cursor:
            cursor.execute('SELECT 1')
        database_ok = True
        error = None
    except Exception as exc:
        database_ok = False
        error = str(exc)

    payload = {
        'status': 'ok' if database_ok else 'degraded',
        'service': settings.SERVICE_NAME,
        'database': 'ok' if database_ok else 'unavailable',
    }
    if error:
        payload['error'] = error
    return JsonResponse(payload, status=200 if database_ok else 503)


@csrf_exempt
@require_GET
def mesh_health(request):
    """What an operator wants when something is wrong.

    Reports the configured model backend and this process's view of HRM and
    ERP. The breaker state is per process (see service_gateway/circuit.py), so
    this describes the process that answered, not the fleet.
    """
    from agent.providers import get_provider

    try:
        provider_status = async_to_sync(get_provider().health)()
    except Exception as exc:
        provider_status = {'ok': False, 'error': str(exc)}

    return JsonResponse({
        'service': settings.SERVICE_NAME,
        'llm': provider_status,
        'breakers': [
            CircuitBreaker.for_service(name).snapshot() for name in ('hrm', 'erp')
        ],
        'allowed_services': settings.ALLOWED_SERVICES,
    })
