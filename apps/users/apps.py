"""App configuration for the users application."""

from django.apps import AppConfig


class UsersConfig(AppConfig):
    """Django AppConfig for users."""

    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.users"
    label = "users"
