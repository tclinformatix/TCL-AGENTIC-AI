"""WSGI entry point.

Kept for management tooling and any synchronous deployment. The production
service runs under ASGI (see ``asgi.py``) because of SSE streaming; serving
this module instead will make chat responses block a worker each.
"""
from django.core.wsgi import get_wsgi_application

from nexora_ai.settings_module import setup_settings_module

setup_settings_module()

application = get_wsgi_application()
