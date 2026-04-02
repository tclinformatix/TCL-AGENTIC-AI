from .base import *
from agentic_ai.settings.base import _as_list

# DEBUG
DEBUG = True

# Hosts
ALLOWED_HOSTS = ['*']

# CORS Allowed origins for development
_raw_cors=_as_list(os.getenv('DEV_CORS_ALLOWED_ORIGINS'))
CORS_ALLOWED_ORIGINS = [h for h in _raw_cors if h]
CORS_ALLOW_ALL_ORIGINS = True

# WSGI APPLICATION
WSGI_APPLICATION = 'agentic_ai.wsgi.application'

# Database
DATABASES = {
    'default': {
        'ENGINE': os.environ.get('DEV_DATABASE_ENGINE'),
        'NAME': os.environ.get('DEV_DATABASE_NAME'),
        'USER': os.environ.get('DEV_DATABASE_USER'),
        'PASSWORD': os.environ.get('DEV_DATABASE_PASSWORD'),
        'HOST': os.environ.get('DEV_DATABASE_HOST'),
        'PORT': os.environ.get('DEV_DATABASE_PORT'),
    }
}

# Cache Configuration
CACHES = {
        "default": {
            "BACKEND": "django_redis.cache.RedisCache",
            "LOCATION": f"redis://:{os.environ.get('REDIS_SERVER_PASSWORD')}@{os.environ.get('VPS_SERVER_IP')}:{os.environ.get('REDIS_SERVER_PORT')}/3",
            "OPTIONS": {
                "CLIENT_CLASS": "django_redis.client.DefaultClient",
            }
        }
    }

#Celery Configuration
CELERY_BROKER_URL = f"redis://:{os.environ.get('REDIS_SERVER_PASSWORD')}@{os.environ.get('VPS_SERVER_IP')}:{os.environ.get('REDIS_SERVER_PORT')}/3"
CELERY_RESULT_BACKEND = f"redis://:{os.environ.get('REDIS_SERVER_PASSWORD')}@{os.environ.get('VPS_SERVER_IP')}:{os.environ.get('REDIS_SERVER_PORT')}/3"
CELERY_ACCEPT_CONTENT = ['json']
CELERY_TASK_SERIALIZER = 'json'
CELERY_RESULT_SERIALIZER = 'json'
CELERY_TIMEZONE = 'Asia/Dhaka'
CELERY_TASK_DEFAULT_QUEUE = f"{os.environ.get('PROJECT_ENVIRONMENT')}_agentic_ai_queue"


# Static files (CSS, JavaScript, Images)
STATIC_URL = 'static/'
# static root
STATIC_ROOT = os.path.join(BASE_DIR, 'staticfiles')
STATICFILES_DIRS = [
        os.path.join(BASE_DIR, 'static'),
    ]
# Media files
MEDIA_ROOT = os.path.join(BASE_DIR, 'Media_Files/')
MEDIA_URL = "/media_files/"


# Resized Image Fields
DJANGORESIZED_DEFAULT_SCALE = 0.5
DJANGORESIZED_DEFAULT_QUALITY = 75
DJANGORESIZED_DEFAULT_KEEP_META = True
DJANGORESIZED_DEFAULT_NORMALIZE_ROTATION = True

# HRM Service Configuration
HRM_API_BASE_URL=os.environ.get('HRM_DEV_API_BASE_URL')
# HRM Auth Configuration
HRM_AUTH_URL = os.environ.get('HRM_DEV_AUTH_URL')
