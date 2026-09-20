"""Endpoints the rest of the mesh calls.

Everything here is gated on :class:`authentication.permissions.IsMeshService`,
not on ``IsAuthenticated``: these are not endpoints a person should be able to
reach with their own token, and ``IsAuthenticated`` would let them.
"""
import logging

from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from authentication.permissions import IsMeshService
from authentication.service_auth import ServiceAuthentication

from . import events

logger = logging.getLogger('nexora_ai.gateway')


class MeshServiceView(APIView):
    """Base for mesh-only endpoints. Signature in, nothing else accepted."""

    authentication_classes = [ServiceAuthentication]
    permission_classes = [IsMeshService]


class PingView(MeshServiceView):
    """Proves the link works in this direction.

    Worth having as a real endpoint rather than a test fixture: when HRM cannot
    reach Nexora AI, the first question is always whether it is the network,
    the secret or the allowlist, and a signed ping distinguishes all three
    without involving a conversation or a model.
    """

    def get(self, request):
        return self._pong(request)

    def post(self, request):
        return self._pong(request)

    @staticmethod
    def _pong(request):
        from django.conf import settings
        return Response({
            'service': settings.SERVICE_NAME,
            'caller': request.user.service_name,
            'status': 'ok',
        })


class EventView(MeshServiceView):
    """Receives events pushed by HRM or ERP."""

    def post(self, request):
        payload = request.data if isinstance(request.data, dict) else {}
        event_type = payload.get('event_type')

        if not event_type:
            return Response(
                {'error': "'event_type' is required"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        handled = events.dispatch(
            event_type, payload.get('data') or {}, request.user.service_name
        )

        # 202 either way: "received" is true whether or not we act on it. See
        # events.dispatch for why an unknown type is not an error.
        return Response(
            {'received': True, 'handled': handled},
            status=status.HTTP_202_ACCEPTED,
        )
