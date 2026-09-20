import os

from celery import Celery

from nexora_ai.redis_config import redis_url
from nexora_ai.settings_module import setup_settings_module

# Also loads .env, so the REDIS_*/PROJECT_ENVIRONMENT reads below see it.
setup_settings_module()

app = Celery('nexora_ai')

# Derived in redis_config so the worker and the web app can never disagree
# about which database they are talking to.
broker_url = redis_url()
app.conf.broker_url = broker_url
app.conf.result_backend = broker_url

app.config_from_object('django.conf:settings', namespace='CELERY')

# Attachment text extraction is the one task that can run for minutes (a large
# PDF) and is the one users never wait on. Everything else in this service is
# short: title generation, health probes, retention sweeps. Routing extraction
# to its own queue keeps a batch of uploads from parking the tasks that do have
# someone waiting.
#
# Routing is opt-in and defaults to the existing default queue, so setting this
# without also running a worker for it would strand every extraction. Point it
# somewhere only after adding:
#
#     celery -A nexora_ai worker -Q production_nexora_ai_files_queue -c 2
#
_files_queue = os.environ.get('CELERY_FILES_QUEUE')
if _files_queue:
    app.conf.task_routes = {
        'conversations.tasks.extract_attachment_text': {'queue': _files_queue},
    }

app.autodiscover_tasks()


@app.task(bind=True)
def debug_task(self):
    print(f'Request: {self.request!r}')
