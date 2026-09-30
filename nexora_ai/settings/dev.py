"""Settings for the development environment."""
from nexora_ai.redis_config import redis_url
from nexora_ai.settings.base import *  # noqa: F401,F403
from nexora_ai.settings.base import _as_list, os

DEBUG = True

ALLOWED_HOSTS = ['*']

_raw_cors = _as_list(os.getenv('DEV_CORS_ALLOWED_ORIGINS'))
CORS_ALLOWED_ORIGINS = [h for h in _raw_cors if h]
CORS_ALLOW_ALL_ORIGINS = True
CSRF_TRUSTED_ORIGINS = _as_list(os.getenv('DEV_CSRF_TRUSTED_ORIGINS'))

DATABASES = {
    'default': {
        'ENGINE': os.environ.get('DEV_DATABASE_ENGINE', 'django.db.backends.postgresql'),
        'NAME': os.environ.get('DEV_DATABASE_NAME'),
        'USER': os.environ.get('DEV_DATABASE_USER'),
        'PASSWORD': os.environ.get('DEV_DATABASE_PASSWORD'),
        'HOST': os.environ.get('DEV_DATABASE_HOST'),
        'PORT': os.environ.get('DEV_DATABASE_PORT'),
        # A pool that is torn down between requests reconnects on every request;
        # against a remote Postgres that is a round trip nobody asked for.
        'CONN_MAX_AGE': 60,
        'CONN_HEALTH_CHECKS': True,
    }
}

# -----------------------------------------------------------------------------
# Redis: cache and Celery. Both derived from redis_config, never typed twice.
# -----------------------------------------------------------------------------
_REDIS_URL = redis_url(environment='development')

CACHES = {
    'default': {
        'BACKEND': 'django_redis.cache.RedisCache',
        'LOCATION': _REDIS_URL,
        'OPTIONS': {
            'CLIENT_CLASS': 'django_redis.client.DefaultClient',
            'SOCKET_CONNECT_TIMEOUT': 2,
            'SOCKET_TIMEOUT': 2,
            # A Redis that is down must not turn every request into a 500. Token
            # validation falls back to asking HRM directly, which is slower but
            # correct; the alternative is a total outage over a cache.
            'IGNORE_EXCEPTIONS': True,
        },
        'KEY_PREFIX': 'nexora_ai',
    }
}
DJANGO_REDIS_IGNORE_EXCEPTIONS = True

CELERY_BROKER_URL = _REDIS_URL
CELERY_RESULT_BACKEND = _REDIS_URL
CELERY_TASK_DEFAULT_QUEUE = 'development_nexora_ai_queue'

# -----------------------------------------------------------------------------
# Sibling services
# -----------------------------------------------------------------------------
HRM_BASE_URL = os.environ.get('DEV_HRM_BASE_URL')
HRM_AUTH_URL = os.environ.get('DEV_HRM_AUTH_URL')
ERP_BASE_URL = os.environ.get('DEV_ERP_BASE_URL')

# -----------------------------------------------------------------------------
# Static and media
# -----------------------------------------------------------------------------
STATIC_URL = 'static/'
STATIC_ROOT = os.path.join(BASE_DIR, 'staticfiles')
STATICFILES_DIRS = [os.path.join(BASE_DIR, 'static')]

MEDIA_ROOT = os.path.join(BASE_DIR, 'Media_Files/')
MEDIA_URL = '/media_files/'
