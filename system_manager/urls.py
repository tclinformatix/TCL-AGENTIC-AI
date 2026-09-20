from django.urls import path

from .views import health, mesh_health, readiness

app_name = 'system_manager'

urlpatterns = [
    path('health/', health, name='health'),
    path('health/ready/', readiness, name='readiness'),
    path('health/mesh/', mesh_health, name='mesh-health'),
]
