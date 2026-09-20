"""Mounted at /api/permission_manager/ -- the path HRM's reconcile expects.

Separate from `urls.py` only because of that path: everything here is the same
mesh-signed traffic as the rest of service_gateway.
"""
from django.urls import path

from .permission_registry import PermissionRegistryView

app_name = 'permission_manager'

urlpatterns = [
    path('permission-registry/', PermissionRegistryView.as_view(), name='permission-registry'),
]
