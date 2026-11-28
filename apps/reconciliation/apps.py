"""App configuration for the reconciliation application."""

from django.apps import AppConfig


class ReconciliationConfig(AppConfig):
    """Django AppConfig for reconciliation."""

    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.reconciliation"
    label = "reconciliation"
