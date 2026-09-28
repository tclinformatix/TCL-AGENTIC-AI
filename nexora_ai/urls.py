"""Root URLconf for Nexora AI.

Two families of routes, and the distinction matters for authentication:

* ``/api/nexora-ai/...``  -- user-facing. Authenticated by the caller's HRM JWT
  (:class:`authentication.drf_auth.HRMJWTAuthentication`).
* ``/api/service/...``    -- mesh-facing. Authenticated by an HMAC signature
  from HRM or ERP (:class:`authentication.service_auth.ServiceAuthentication`).

Nothing is authenticated by a locally held password: this service has no user
table of its own and never will.
"""
from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.urls import include, path

urlpatterns = [
    path('admin/', admin.site.urls),
    path('api/nexora-ai/', include('conversations.urls')),
    # Same prefix and the same auth: reading a BOQ is part of the assistant,
    # not a separate product, so it is gated on the same `nexora-ai` feature.
    path('api/nexora-ai/', include('boq_ingest.urls')),
    path('api/service/', include('service_gateway.urls')),
    # HRM's `reconcile_permissions` asks every sibling service for its
    # permission registry at this exact path, so it is mounted where HRM
    # looks rather than under /api/service/ with the rest of the mesh.
    path('api/permission_manager/', include('service_gateway.registry_urls')),
    path('', include('system_manager.urls')),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
