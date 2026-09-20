"""Permission classes.

The distinction these draw is the one that matters in this service: a request
is either *a person* (an HRM JWT) or *a sibling service* (a mesh signature),
and almost no endpoint should accept both without knowing which it got.
``IsAuthenticated`` alone would accept either, which is why it is not used
directly on anything here.
"""
from rest_framework.permissions import BasePermission

from .models import NexoraUser, ServiceIdentity


class IsNexoraUser(BasePermission):
    """A person, authenticated by HRM, who is not blocked."""

    message = 'Authentication with a valid Nexora account is required.'

    def has_permission(self, request, view):
        user = getattr(request, 'user', None)
        if not isinstance(user, NexoraUser):
            return False
        # HRM keeps a user row active while marking it blocked; the token still
        # validates. Blocked has to be enforced by every consumer separately.
        return bool(user.is_active and not user.is_blocked)


class IsMeshService(BasePermission):
    """A signed request from a sibling service."""

    message = 'This endpoint is only callable by a Nexora service.'

    def has_permission(self, request, view):
        return isinstance(getattr(request, 'user', None), ServiceIdentity)


class IsOwner(BasePermission):
    """The object belongs to the person asking.

    Everything user-owned in this service carries ``user_id`` -- HRM's integer
    id, copied at creation. Comparison is on that, never on username, which a
    person can be given a new one of.
    """

    message = 'You do not have access to this conversation.'

    def has_object_permission(self, request, view, obj):
        user = getattr(request, 'user', None)
        if not isinstance(user, NexoraUser):
            return False
        return getattr(obj, 'user_id', None) == user.id
