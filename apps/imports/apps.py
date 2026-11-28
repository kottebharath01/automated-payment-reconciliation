"""App configuration for the imports application."""

from django.apps import AppConfig


class ImportsConfig(AppConfig):
    """Django AppConfig for imports."""

    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.imports"
    label = "imports"
