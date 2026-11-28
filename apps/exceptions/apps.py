"""App configuration for the exceptions application."""

from django.apps import AppConfig


class ExceptionsConfig(AppConfig):
    """Django AppConfig for exceptions."""

    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.exceptions"
    label = "exceptions"
