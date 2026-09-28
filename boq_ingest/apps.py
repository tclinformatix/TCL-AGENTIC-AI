from django.apps import AppConfig


class BOQIngestConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'boq_ingest'
    verbose_name = 'BOQ ingestion'
