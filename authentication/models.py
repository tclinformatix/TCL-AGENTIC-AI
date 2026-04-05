"""
Agentic AI User Model

In-memory user proxy built from the HRM token-validation response.
No local database table — all identity data lives in HRM.
"""


class AgenticAIUser:
    """
    Represents an authenticated HRM user inside the Agentic AI service.

    Created from the dict returned by HRM's /api/auth/service/validate-token/
    endpoint.  Implements the minimal Django user interface so DRF permission
    classes, logging helpers, etc. all work as expected.
    """

    def __init__(self, user_data: dict):
        if not isinstance(user_data, dict):
            raise TypeError("user_data must be a dictionary")
        if 'user_id' not in user_data:
            raise ValueError("user_data must contain 'user_id'")
        if 'username' not in user_data:
            raise ValueError("user_data must contain 'username'")

        # Core identity
        self.id          = user_data['user_id']
        self.pk          = self.id
        self.username    = user_data.get('username', '')
        self.email       = user_data.get('email', '')
        self.employee_id = user_data.get('employee_id', '')

        # Business context (useful for tools that call ERP/HRM endpoints)
        self.company_reference_id  = user_data.get('company_reference_id')
        self.location_reference_id = user_data.get('location_reference_id')

        # Status flags
        self.is_admin     = user_data.get('is_admin', False)
        self.is_blocked   = user_data.get('is_blocked', False)
        self.is_verified  = user_data.get('is_verified', False)
        self.is_active    = user_data.get('is_active', True)
        self.is_staff     = user_data.get('is_staff', False)
        self.is_superuser = user_data.get('is_superuser', False)

        # Authorization data (from HRM)
        self.permissions = user_data.get('permissions', [])
        self.groups      = user_data.get('groups', [])
        if not isinstance(self.permissions, list):
            self.permissions = []
        if not isinstance(self.groups, list):
            self.groups = []

        # Django interface compatibility
        self.is_authenticated = True
        self.is_anonymous     = False

    # ------------------------------------------------------------------
    # Django permission interface
    # ------------------------------------------------------------------

    def has_perm(self, permission):
        if self.is_superuser:
            return True
        return permission in self.permissions

    def has_perms(self, permissions):
        if self.is_superuser:
            return True
        return all(p in self.permissions for p in permissions)

    def has_module_perms(self, app_label):
        if self.is_superuser:
            return True
        return any(p.startswith(f'{app_label}.') for p in self.permissions)

    def in_group(self, group_name: str) -> bool:
        return group_name in self.groups

    def get_all_permissions(self):
        return set(self.permissions)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def is_account_active(self) -> bool:
        return self.is_active and not self.is_blocked

    def __str__(self):
        return self.username

    def __repr__(self):
        return (
            f"AgenticAIUser(id={self.id!r}, "
            f"username={self.username!r}, "
            f"employee_id={self.employee_id!r})"
        )
