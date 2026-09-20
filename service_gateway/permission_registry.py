"""What this service asks HRM to make grantable.

HRM owns the Feature / Action / Permission tables for the whole suite. It
cannot see into this process, so a feature name used here is, from HRM's point
of view, a name nobody has ever heard of -- and a gate on a feature that does
not exist denies everyone, permanently and silently.

`reconcile_permissions` over in HRM closes that gap by asking each sibling
service what it enforces. ERP answers from its decorator registry; this service
has no decorators to read, because its gate is a single feature covering the
whole assistant rather than one per endpoint. So the answer is declared here,
explicitly, which is also the honest shape: there is exactly one thing to grant.

The payload is the shape HRM's `snapshot_from_payload` parses. Features land
under a root named after the service, so they stay visibly separate from HRM's
own menu tree.
"""
import logging

from django.conf import settings
from rest_framework.response import Response
from rest_framework.views import APIView

from authentication.permissions import (
    NEXORA_AI_ACTION,
    NEXORA_AI_FEATURE,
    IsMeshService,
)
from authentication.service_auth import ServiceAuthentication

logger = logging.getLogger('nexora_ai.gateway')

# feature name -> what HRM should know about it.
FEATURES = {
    NEXORA_AI_FEATURE: {
        'label': 'Nexora AI',
        'actions': [NEXORA_AI_ACTION],
    },
}


def snapshot(service_name):
    """The registry payload, in HRM's expected shape."""
    return {
        'service': service_name,
        'features': {
            name: {'label': spec['label'], 'actions': list(spec['actions'])}
            for name, spec in FEATURES.items()
        },
    }


class PermissionRegistryView(APIView):
    """Every (feature, action) pair this service gates on.

    Service-to-service only, signed with the same HMAC scheme as everything
    else in the mesh, so no new credential is involved.

    POST is what HRM uses -- the signature covers the body, and signing an
    empty GET body would be a second path to keep working. GET is accepted too,
    for reading it by hand during an investigation.
    """

    authentication_classes = [ServiceAuthentication]
    permission_classes = [IsMeshService]

    # The default throttles read the cache before the view runs; a cache
    # outage would then surface to HRM as an unreachable source rather than as
    # what it is. Rate limiting buys nothing here: the caller is a signed
    # sibling service and the request count is one per reconcile.
    throttle_classes = []

    def get(self, request):
        return self._registry()

    def post(self, request):
        return self._registry()

    @staticmethod
    def _registry():
        payload = snapshot(settings.SERVICE_NAME)
        payload['feature_count'] = len(payload['features'])
        return Response(payload)
