"""ASGI entry point.

This service is served by uvicorn, not gunicorn. That is not a preference: the
chat endpoint streams tokens to the browser over SSE, and a response that stays
open for the length of a model generation would hold a synchronous worker
hostage for every one of those seconds. Under ASGI the same generation costs an
idle coroutine.
"""
from django.core.asgi import get_asgi_application

from nexora_ai.settings_module import setup_settings_module

setup_settings_module()

application = get_asgi_application()
