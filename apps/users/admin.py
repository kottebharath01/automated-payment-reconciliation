"""Django Admin configuration for custom users and read-only audit logs."""

from django.contrib import admin
from django.contrib.auth.admin import UserAdmin

from apps.users.models import AuditLog, User


@admin.register(User)
class CustomUserAdmin(UserAdmin):
    """Admin configuration for the custom User model."""

    list_display = ("username", "email", "role", "is_active", "is_staff", "date_joined")
    list_filter = ("role", "is_active", "is_staff", "is_superuser")
    search_fields = ("username", "email", "first_name", "last_name")
    ordering = ("id",)

    fieldsets = UserAdmin.fieldsets + (
        ("Application Role", {"fields": ("role",)}),
    )
    add_fieldsets = UserAdmin.add_fieldsets + (
        ("Application Role", {"fields": ("email", "role")}),
    )


@admin.register(AuditLog)
class AuditLogAdmin(admin.ModelAdmin):
    """Strictly read-only Django Admin interface for AuditLog records."""

    list_display = ("id", "action", "entity_type", "entity_id", "user", "created_at")
    list_filter = ("action", "entity_type", "created_at")
    search_fields = ("action", "entity_type", "entity_id", "description", "user__username")
    ordering = ("-created_at", "-id")
    readonly_fields = (
        "id",
        "user",
        "action",
        "entity_type",
        "entity_id",
        "description",
        "metadata",
        "created_at",
    )

    def has_add_permission(self, request) -> bool:
        """Disable creating audit logs manually in Django Admin."""
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        """Disable editing audit logs in Django Admin."""
        return False

    def has_delete_permission(self, request, obj=None) -> bool:
        """Disable deleting audit logs in Django Admin."""
        return False
