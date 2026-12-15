"""Settings for the staging environment: production's settings on staging's own data.

The .env on the staging server uses production's variable names with staging values, so
this module refuses to load on a database that is not staging's.
"""
from django.core.exceptions import ImproperlyConfigured

from nexora_ai.redis_config import redis_db, redis_url
from nexora_ai.settings.prod import *  # noqa: F401,F403
from nexora_ai.settings.prod import CACHES, DATABASES, os

if os.environ.get('PROJECT_ENVIRONMENT') != 'staging':
    raise ImproperlyConfigured("Staging settings need PROJECT_ENVIRONMENT='staging'.")

if not (DATABASES['default']['NAME'] or '').endswith('-STAGING'):
    raise ImproperlyConfigured(
        f"Staging will not run on database {DATABASES['default']['NAME']!r}: "
        "its name must end in -STAGING.")

if redis_db('staging') != '15':
    raise ImproperlyConfigured("REDIS_DB must be 15 (or unset) on staging.")

_REDIS_URL = redis_url(environment='staging')
CACHES = {'default': {**CACHES['default'], 'LOCATION': _REDIS_URL, 'KEY_PREFIX': 'nexora_ai_staging'}}
CELERY_BROKER_URL = CELERY_RESULT_BACKEND = _REDIS_URL
CELERY_TASK_DEFAULT_QUEUE = 'staging_nexora_ai_queue'
