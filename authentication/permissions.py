"""Permission classes.

The distinction these draw is the one that matters in this service: a request
is either *a person* (an HRM JWT) or *a sibling service* (a mesh signature),
and almost no endpoint should accept both without knowing which it got.
``IsAuthenticated`` alone would accept either, which is why it is not used
directly on anything here.
"""
from rest_framework.exceptions import APIException
from rest_framework.permissions import BasePermission

from .models import NexoraUser, ServiceIdentity
from .permission_client import HRMPermissionClient, PermissionCheckError

# The feature HRM grants to let someone use the assistant at all. It exists as
# a Feature row over there, created by `reconcile_permissions` from the
# registry this service publishes; see service_gateway/permission_registry.py.
NEXORA_AI_FEATURE = 'nexora-ai'
NEXORA_AI_ACTION = 'view'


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

    Everything user-owned in this service carries ``user_id`` -- HRM's user id
    (a UUID), copied at creation. Comparison is on that, never on username,
    which a person can be given a new one of.
    """

    message = 'You do not have access to this conversation.'

    def has_object_permission(self, request, view, obj):
        user = getattr(request, 'user', None)
        if not isinstance(user, NexoraUser):
            return False
        return getattr(obj, 'user_id', None) == user.id


class PermissionServiceUnavailable(APIException):
    """HRM could not be asked whether the caller is allowed in.

    A 503, emphatically not a 403: the difference is "we do not know" versus
    "no", and answering 403 would tell a user they had lost access they still
    hold, and send the frontend to hide the button permanently.
    """

    status_code = 503
    default_detail = 'Permission service unavailable.'
    default_code = 'permission_service_unavailable'


def user_has_ai_access(user):
    """Does this person hold the Nexora AI feature?

    Split out from the permission class so the streaming endpoint -- a plain
    async Django view, with no DRF permission machinery -- can ask exactly the
    same question rather than growing its own second answer.

    Raises :class:`PermissionServiceUnavailable` when HRM cannot be reached.
    """
    if not isinstance(user, NexoraUser):
        return False
    if not (user.is_active and not user.is_blocked):
        return False
    try:
        return HRMPermissionClient.has_feature(user, NEXORA_AI_FEATURE, NEXORA_AI_ACTION)
    except PermissionCheckError as exc:
        raise PermissionServiceUnavailable(exc.message)


class HasNexoraAIAccess(BasePermission):
    """A person who is allowed to use the assistant.

    Every user-facing endpoint in this service gates on this rather than on
    :class:`IsNexoraUser`. Hiding the button in the frontend is a courtesy to
    the user; this is what actually decides, because a hidden button is still
    a reachable URL.
    """

    message = 'You do not have access to Nexora AI.'

    def has_permission(self, request, view):
        return user_has_ai_access(getattr(request, 'user', None))
