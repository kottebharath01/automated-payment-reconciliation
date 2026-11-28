"""App configuration for the payments application."""

from django.apps import AppConfig


class PaymentsConfig(AppConfig):
    """Django AppConfig for payments."""

    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.payments"
    label = "payments"
