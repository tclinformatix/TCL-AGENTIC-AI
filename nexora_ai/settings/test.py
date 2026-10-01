"""Settings for the automated test suite.

Three deliberate departures from every other environment, each one a thing that
has bitten a sibling repo:

* **Local-memory cache.** The auth client caches token validations. Against the
  shared Redis, one test's cached validation would answer another test's
  request -- and the suite's results would depend on what a developer had run
  five minutes earlier on the same Redis database.
* **Eager Celery.** Tasks run inline, so a test can assert on their effects
  without a worker.
* **No network.** The test runner replaces the HTTP session with one that
  refuses, so a test that forgot to patch a client fails loudly here instead of
  quietly calling the real HRM dev server (which is what HRM's suite used to do).
"""
from nexora_ai.settings.base import *  # noqa: F401,F403
from nexora_ai.settings.base import _as_list, os

DEBUG = False

ALLOWED_HOSTS = ['*']
CORS_ALLOW_ALL_ORIGINS = True

DATABASES = {
    'default': {
        'ENGINE': os.environ.get('TEST_DATABASE_ENGINE', 'django.db.backends.postgresql'),
        'NAME': os.environ.get('TEST_DATABASE_NAME'),
        'USER': os.environ.get('TEST_DATABASE_USER'),
        'PASSWORD': os.environ.get('TEST_DATABASE_PASSWORD'),
        'HOST': os.environ.get('TEST_DATABASE_HOST'),
        'PORT': os.environ.get('TEST_DATABASE_PORT'),
    }
}

CACHES = {
    'default': {
        'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
        'LOCATION': 'nexora-ai-tests',
    }
}

# No vision reads in tests: a scanned attachment must not reach for a model.
NEXORA_AI_ATTACHMENT_VISION = 'off'

CELERY_TASK_ALWAYS_EAGER = True
CELERY_TASK_EAGER_PROPAGATES = True
CELERY_BROKER_URL = 'memory://'
CELERY_RESULT_BACKEND = 'cache+memory://'
CELERY_TASK_DEFAULT_QUEUE = 'test_nexora_ai_queue'

TEST_RUNNER = 'nexora_ai.test_runner.OfflineMeshRunner'

# Fixed, obviously-fake values. Tests that exercise signing assert against
# these, so a developer's real .env can never change what the suite proves.
SERVICE_NAME = 'nexora_ai'
ALLOWED_SERVICES = ['hrm', 'erp_service']
SERVICE_AUTH_SECRET = 'test-shared-mesh-secret'
SERVICE_SECRET_NEXORA_AI_TO_HRM = 'test-pair-secret-to-hrm'
SERVICE_SECRET_NEXORA_AI_TO_ERP = 'test-pair-secret-to-erp'

HRM_BASE_URL = 'http://hrm.test.invalid'
HRM_AUTH_URL = 'http://hrm.test.invalid/api/auth/service/validate-token/'
ERP_BASE_URL = 'http://erp.test.invalid'

# Hashing a password is the single slowest thing Django does by default, and
# nothing here depends on it being slow.
PASSWORD_HASHERS = ['django.contrib.auth.hashers.MD5PasswordHasher']

# Throttling counts against the cache, which is shared across a test process.
# A suite that makes 31 chat requests would otherwise start failing on the 31st
# for reasons that have nothing to do with what it is testing.
REST_FRAMEWORK = {**REST_FRAMEWORK, 'DEFAULT_THROTTLE_RATES': {  # noqa: F405
    'nexora_ai_chat': None,
    'nexora_ai_upload': None,
}}

LLM_PROVIDER = 'echo'
LLM_MODEL = 'test-model'
LLM_BASE_URL = 'http://llm.test.invalid'

# Fixed 'off', for the same reason SERVICE_AUTH_SECRET etc. are fixed above: a
# developer's real .env -- including a shadow-mode rollout on their own dev
# server -- must never change what the suite proves. Tests that specifically
# exercise shadow mode (tests/agent/test_loop.py) turn it on explicitly with
# @override_settings, which this does not block.
NEXORA_AI_INTERPRETER = 'off'
NEXORA_AI_FIND_CAPABILITY = 'off'
NEXORA_AI_FIGURE_GATE = 'off'
NEXORA_AI_FACTS_BLOCK = 'off'

MEDIA_ROOT = os.path.join(BASE_DIR, 'Media_Files', 'test')  # noqa: F405
STATIC_URL = 'static/'
STATIC_ROOT = os.path.join(BASE_DIR, 'staticfiles')  # noqa: F405

LOGGING['handlers']['console']['level'] = 'CRITICAL'  # noqa: F405
for _logger in LOGGING['loggers'].values():  # noqa: F405
    _logger['level'] = 'CRITICAL'
