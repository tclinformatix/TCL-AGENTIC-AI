"""Pick the settings module for an entry point from PROJECT_ENVIRONMENT.

Every entry point -- manage.py, celery.py, asgi.py, wsgi.py -- needs the same
mapping. HRM learned this the hard way: its Celery worker defaulted to
``settings.base``, which defines no DATABASES or CELERY_* of its own, so the
worker silently read a different database than the web app. Keeping the mapping
in one place is what stops that happening here.
"""
import os

from dotenv import load_dotenv

_SETTINGS_BY_ENVIRONMENT = {
    'development': 'nexora_ai.settings.dev',
    'production': 'nexora_ai.settings.prod',
    'test': 'nexora_ai.settings.test',
    'true_test': 'nexora_ai.settings.true_test',
    'staging': 'nexora_ai.settings.staging',
}

DEFAULT_SETTINGS_MODULE = 'nexora_ai.settings.dev'


def setup_settings_module():
    """Set DJANGO_SETTINGS_MODULE unless it is already exported, and return it."""
    load_dotenv()
    settings_module = _SETTINGS_BY_ENVIRONMENT.get(
        os.environ.get('PROJECT_ENVIRONMENT'), DEFAULT_SETTINGS_MODULE
    )
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', settings_module)
    return os.environ['DJANGO_SETTINGS_MODULE']
