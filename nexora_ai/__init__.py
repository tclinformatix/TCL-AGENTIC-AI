"""Nexora AI -- the agentic service of the Nexora suite.

Importing the Celery app here is what makes ``@shared_task`` bind to it when
Django starts, so tasks are registered whether the process came up through
manage.py, uvicorn or the worker itself.
"""
from .celery import app as celery_app

__all__ = ('celery_app',)
