"""The user object, which is not a database row.

Nexora AI has no user table. It cannot create an account, reset a password or
change a permission, and that is the point: HRM is the only system in the suite
that decides who someone is and what they may do.

What arrives instead is a dict from HRM's token-validation endpoint, wrapped in
:class:`NexoraUser` so that Django and DRF -- both of which expect
``request.user`` to answer ``is_authenticated``, ``has_perm`` and friends -- can
work with it unchanged.

Deliberately immutable after construction. A thread cannot observe a
half-updated user, and no code can talk itself into "fixing up" a permission
locally: the only way to change what this object says is to change it in HRM.
"""
import uuid


def _coerce_id(value):
    """HRM's user id as a UUID when it is one, otherwise unchanged."""
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except (ValueError, AttributeError, TypeError):
        return value


class NexoraUser:
    """A person, as HRM described them at the moment their token was validated."""

    # Django asks for these on any object it is handed as a user.
    is_authenticated = True
    is_anonymous = False

    def __init__(self, user_data):
        if not isinstance(user_data, dict):
            raise TypeError("user_data must be a dictionary")
        if 'user_id' not in user_data:
            raise ValueError("user_data must contain 'user_id'")
        if 'username' not in user_data:
            raise ValueError("user_data must contain 'username'")

        # HRM's user id is a UUID, and it arrives over JSON as a string. It is
        # coerced here because the difference is invisible until it bites:
        # `UUID(x) == str(x)` is False, so an ownership check comparing a row's
        # UUID against a raw string would refuse the owner their own data, and
        # an ORM filter would raise rather than return nothing.
        #
        # A value that is not a UUID is kept as-is rather than rejected, so a
        # deployment whose HRM uses integer ids still works.
        self.id = _coerce_id(user_data['user_id'])
        self.pk = self.id
        self.username = user_data.get('username', '')
        self.email = user_data.get('email', '')
        self.employee_id = user_data.get('employee_id', '')

        # Scope. Every conversation is stamped with the company the person
        # belonged to when it started, so a transfer cannot retroactively move
        # someone else's history into their new company's view.
        self.company_reference_id = user_data.get('company_reference_id')
        self.location_reference_id = user_data.get('location_reference_id')

        self.is_admin = user_data.get('is_admin', False)
        self.is_blocked = user_data.get('is_blocked', False)
        self.is_verified = user_data.get('is_verified', False)
        self.is_active = user_data.get('is_active', True)
        self.is_staff = user_data.get('is_staff', False)
        self.is_superuser = user_data.get('is_superuser', False)

        permissions = user_data.get('permissions', [])
        groups = user_data.get('groups', [])
        self.permissions = list(permissions) if isinstance(permissions, list) else []
        self.groups = list(groups) if isinstance(groups, list) else []

        # Kept so a view can forward the caller's own token downstream without
        # re-reading the Authorization header. Set by whoever validated it.
        self.token = user_data.get('_token')

    def __str__(self):
        return self.username

    def __repr__(self):
        return f"NexoraUser(id={self.id}, username={self.username!r})"

    def has_perm(self, permission, obj=None):
        if self.is_superuser:
            return True
        return permission in self.permissions

    def has_perms(self, permissions, obj=None):
        if self.is_superuser:
            return True
        return all(perm in self.permissions for perm in permissions)

    def has_module_perms(self, app_label):
        if self.is_superuser:
            return True
        return any(perm.startswith(f'{app_label}.') for perm in self.permissions)

    def in_group(self, group_name):
        return group_name in self.groups

    def get_username(self):
        return self.username


class ServiceIdentity:
    """A sibling service, when HRM or ERP calls us rather than a person.

    Answers ``is_authenticated`` so DRF's permission machinery works, but is
    emphatically not a user: it has no permissions of its own, and
    :class:`authentication.permissions.IsMeshService` is what a service-facing
    view should gate on. A view that gates on ``IsAuthenticated`` alone would
    accept either, which is almost never what anyone means.
    """

    is_authenticated = True
    is_anonymous = False
    is_service = True

    # Django compatibility. A service is nobody, so these are all falsey.
    pk = None
    id = None
    is_active = True
    is_staff = False
    is_superuser = False

    def __init__(self, service_name):
        self.service_name = service_name
        self.username = f'service:{service_name}'

    def __str__(self):
        return self.username

    def __repr__(self):
        return f"ServiceIdentity(service_name={self.service_name!r})"

    def has_perm(self, permission, obj=None):
        # A service holds no user permissions. Anything gated on a person's
        # rights must be called with that person's token, not as the service.
        return False

    def has_perms(self, permissions, obj=None):
        return False

    def has_module_perms(self, app_label):
        return False
