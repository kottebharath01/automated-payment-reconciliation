"""App configuration for the reports application."""

from django.apps import AppConfig


class ReportsConfig(AppConfig):
    """Django AppConfig for reports."""

    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.reports"
    label = "reports"
