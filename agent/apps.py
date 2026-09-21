from django.apps import AppConfig


class AgentConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'agent'
    verbose_name = 'Nexora AI agent runtime'

    def ready(self):
        """Register the tool catalogue.

        At startup rather than on first use, so a tool with a broken
        declaration -- a duplicate name, a malformed schema -- takes the
        process down at boot where somebody is watching, instead of silently
        not existing until a user asks for it.
        """
        from .tools import load_catalog

        load_catalog()
