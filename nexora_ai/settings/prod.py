"""Settings for the production environment."""
from nexora_ai.redis_config import redis_url
from nexora_ai.settings.base import *  # noqa: F401,F403
from nexora_ai.settings.base import _as_bool, _as_int, _as_list, os

DEBUG = False

ALLOWED_HOSTS = [h for h in _as_list(os.getenv('PROD_ALLOWED_HOSTS')) if h]

_raw_cors = _as_list(os.getenv('PROD_CORS_ALLOWED_ORIGINS'))
CORS_ALLOWED_ORIGINS = [h for h in _raw_cors if h]
# Never all origins in production: the browser sends the user's HRM token to
# this service, and CORS is what stops another site asking for it.
CORS_ALLOW_ALL_ORIGINS = False
CSRF_TRUSTED_ORIGINS = _as_list(os.getenv('PROD_CSRF_TRUSTED_ORIGINS'))

# TLS is terminated at nginx, so trust its header rather than looking for a
# secure socket here -- without this Django sees plain HTTP and the redirect
# below would loop forever.
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
SECURE_SSL_REDIRECT = True
SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = 'same-origin'
X_FRAME_OPTIONS = 'DENY'

# HSTS. Deliberately conservative: one year on this host only, with no
# `preload` and no `include_subdomains`. Those two are effectively
# irreversible -- a browser that has seen them refuses plain HTTP to every
# sibling subdomain for the full year, and there is no way to take it back
# early. Turn them on only once every Nexora host is known to be HTTPS-only.
SECURE_HSTS_SECONDS = _as_int(os.environ.get('SECURE_HSTS_SECONDS'), 31536000)
SECURE_HSTS_INCLUDE_SUBDOMAINS = _as_bool(os.environ.get('SECURE_HSTS_INCLUDE_SUBDOMAINS'), False)
SECURE_HSTS_PRELOAD = _as_bool(os.environ.get('SECURE_HSTS_PRELOAD'), False)

DATABASES = {
    'default': {
        'ENGINE': os.environ.get('PROD_DATABASE_ENGINE', 'django.db.backends.postgresql'),
        'NAME': os.environ.get('PROD_DATABASE_NAME'),
        'USER': os.environ.get('PROD_DATABASE_USER'),
        'PASSWORD': os.environ.get('PROD_DATABASE_PASSWORD'),
        'HOST': os.environ.get('PROD_DATABASE_HOST'),
        'PORT': os.environ.get('PROD_DATABASE_PORT'),
        'CONN_MAX_AGE': 120,
        'CONN_HEALTH_CHECKS': True,
    }
}

# -----------------------------------------------------------------------------
# Redis: cache and Celery. Both derived from redis_config, never typed twice.
# -----------------------------------------------------------------------------
_REDIS_URL = redis_url(environment='production')

CACHES = {
    'default': {
        'BACKEND': 'django_redis.cache.RedisCache',
        'LOCATION': _REDIS_URL,
        'OPTIONS': {
            'CLIENT_CLASS': 'django_redis.client.DefaultClient',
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
CELERY_TASK_DEFAULT_QUEUE = 'production_nexora_ai_queue'

# -----------------------------------------------------------------------------
# Sibling services
# -----------------------------------------------------------------------------
HRM_BASE_URL = os.environ.get('PROD_HRM_BASE_URL')
HRM_AUTH_URL = os.environ.get('PROD_HRM_AUTH_URL')
ERP_BASE_URL = os.environ.get('PROD_ERP_BASE_URL')

# -----------------------------------------------------------------------------
# Static and media
# -----------------------------------------------------------------------------
STATIC_URL = 'static/'
STATIC_ROOT = os.path.join(BASE_DIR, 'staticfiles')
STATICFILES_DIRS = [os.path.join(BASE_DIR, 'static')]

MEDIA_ROOT = os.path.join(BASE_DIR, 'Media_Files/')
MEDIA_URL = '/media_files/'
