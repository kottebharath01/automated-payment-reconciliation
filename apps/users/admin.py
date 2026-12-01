"""Django Admin configuration for superuser-restricted users and read-only audit logs."""

from typing import Any

from django.contrib import admin
from django.contrib.admin.utils import unquote
from django.contrib.auth.admin import UserAdmin
from django.core.exceptions import PermissionDenied
from django.db import transaction
from rest_framework.authtoken.models import Token

from apps.users.audit_services import record_audit_log
from apps.users.models import AuditLog, User

TRACKED_ADMIN_SCALAR_FIELDS = (
    "username",
    "email",
    "first_name",
    "last_name",
    "role",
    "is_active",
    "is_staff",
    "is_superuser",
)


def _is_active_superuser(user) -> bool:
    """Return True only when user is authenticated, active, staff, and superuser."""
    return bool(
        user
        and getattr(user, "is_authenticated", False)
        and getattr(user, "is_active", False)
        and getattr(user, "is_staff", False)
        and getattr(user, "is_superuser", False)
    )


def _snapshot_user_state(user_obj: User) -> dict[str, Any]:
    """Capture non-secret scalar and permission fields for before/after admin audit logs."""
    state: dict[str, Any] = {
        field: getattr(user_obj, field) for field in TRACKED_ADMIN_SCALAR_FIELDS
    }
    state["groups"] = sorted(user_obj.groups.values_list("name", flat=True))
    state["user_permissions"] = sorted(
        user_obj.user_permissions.values_list("codename", flat=True)
    )
    return state


@admin.register(User)
class CustomUserAdmin(UserAdmin):
    """Superuser-only Django Admin interface for the custom User model with AuditLog tracking."""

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

    @staticmethod
    def _require_superuser(request) -> None:
        """Enforce active superuser authorization defensively on admin mutations."""
        if not _is_active_superuser(getattr(request, "user", None)):
            raise PermissionDenied(
                "Only active superusers are authorized to access user administration."
            )

    def has_module_permission(self, request) -> bool:
        return _is_active_superuser(getattr(request, "user", None))

    def has_view_permission(self, request, obj=None) -> bool:
        return _is_active_superuser(getattr(request, "user", None))

    def has_add_permission(self, request) -> bool:
        return _is_active_superuser(getattr(request, "user", None))

    def has_change_permission(self, request, obj=None) -> bool:
        return _is_active_superuser(getattr(request, "user", None))

    def has_delete_permission(self, request, obj=None) -> bool:
        return _is_active_superuser(getattr(request, "user", None))

    def get_queryset(self, request):
        if not _is_active_superuser(getattr(request, "user", None)):
            return self.model.objects.none()
        return super().get_queryset(request)

    def get_actions(self, request):
        if not _is_active_superuser(getattr(request, "user", None)):
            return {}
        return super().get_actions(request)

    def get_readonly_fields(self, request, obj=None):
        if not _is_active_superuser(getattr(request, "user", None)):
            return tuple(field.name for field in self.model._meta.fields) + (
                "groups",
                "user_permissions",
            )
        return super().get_readonly_fields(request, obj)

    def save_model(self, request, obj, form, change) -> None:
        self._require_superuser(request)
        with transaction.atomic():
            before_state = None
            if change and obj.pk:
                prev = (
                    User.objects.prefetch_related("groups", "user_permissions")
                    .filter(pk=obj.pk)
                    .first()
                )
                if prev is not None:
                    before_state = _snapshot_user_state(prev)

            super().save_model(request, obj, form, change)

            if not obj.is_active:
                Token.objects.filter(user=obj).delete()

            after_scalar = {
                field: getattr(obj, field) for field in TRACKED_ADMIN_SCALAR_FIELDS
            }
            if not change or before_state is None:
                record_audit_log(
                    user=request.user,
                    action="USER_ADMIN_CREATED",
                    entity_type="USER",
                    entity_id=obj.id,
                    description=(
                        f"Superuser '{request.user.username}' created user '{obj.username}' "
                        "via Django Admin."
                    ),
                    metadata={
                        "target_username": obj.username,
                        "before": None,
                        "after": after_scalar,
                    },
                )
            else:
                changed = [
                    field
                    for field in TRACKED_ADMIN_SCALAR_FIELDS
                    if before_state[field] != after_scalar[field]
                ]
                if changed:
                    record_audit_log(
                        user=request.user,
                        action="USER_ADMIN_UPDATED",
                        entity_type="USER",
                        entity_id=obj.id,
                        description=(
                            f"Superuser '{request.user.username}' updated user '{obj.username}' "
                            f"({', '.join(changed)}) via Django Admin."
                        ),
                        metadata={
                            "target_username": obj.username,
                            "changed_fields": changed,
                            "before": {field: before_state[field] for field in changed},
                            "after": {field: after_scalar[field] for field in changed},
                        },
                    )
                obj._admin_before_m2m = {
                    "groups": before_state["groups"],
                    "user_permissions": before_state["user_permissions"],
                }

    def save_related(self, request, form, formsets, change) -> None:
        self._require_superuser(request)
        with transaction.atomic():
            obj = form.instance
            before_m2m = getattr(obj, "_admin_before_m2m", None)
            if before_m2m is None and change and obj.pk:
                prev = (
                    User.objects.prefetch_related("groups", "user_permissions")
                    .filter(pk=obj.pk)
                    .first()
                )
                if prev is not None:
                    before_m2m = {
                        "groups": sorted(prev.groups.values_list("name", flat=True)),
                        "user_permissions": sorted(
                            prev.user_permissions.values_list("codename", flat=True)
                        ),
                    }

            super().save_related(request, form, formsets, change)

            after_m2m = {
                "groups": sorted(obj.groups.values_list("name", flat=True)),
                "user_permissions": sorted(
                    obj.user_permissions.values_list("codename", flat=True)
                ),
            }
            if before_m2m is None:
                before_m2m = {"groups": [], "user_permissions": []}
            changed_m2m = [
                key for key in ("groups", "user_permissions") if before_m2m[key] != after_m2m[key]
            ]
            if changed_m2m:
                record_audit_log(
                    user=request.user,
                    action="USER_ADMIN_PERMISSIONS_UPDATED",
                    entity_type="USER",
                    entity_id=obj.id,
                    description=(
                        f"Superuser '{request.user.username}' updated "
                        f"{', '.join(changed_m2m)} for user '{obj.username}' via Django Admin."
                    ),
                    metadata={
                        "target_username": obj.username,
                        "changed_fields": changed_m2m,
                        "before": {key: before_m2m[key] for key in changed_m2m},
                        "after": {key: after_m2m[key] for key in changed_m2m},
                    },
                )

    def delete_model(self, request, obj) -> None:
        self._require_superuser(request)
        with transaction.atomic():
            before_state = _snapshot_user_state(obj)
            deleted_id = obj.id
            deleted_username = obj.username
            acting_user = request.user
            super().delete_model(request, obj)
            log_actor = None if acting_user.id == deleted_id else acting_user
            record_audit_log(
                user=log_actor,
                action="USER_ADMIN_DELETED",
                entity_type="USER",
                entity_id=deleted_id,
                description=(
                    f"Superuser '{acting_user.username}' deleted user '{deleted_username}' "
                    "via Django Admin."
                ),
                metadata={
                    "target_username": deleted_username,
                    "before": before_state,
                    "after": None,
                },
            )

    def delete_queryset(self, request, queryset) -> None:
        self._require_superuser(request)
        with transaction.atomic():
            snapshots = [(u.id, u.username, _snapshot_user_state(u)) for u in queryset]
            acting_user = request.user
            super().delete_queryset(request, queryset)
            for deleted_id, deleted_username, before_state in snapshots:
                log_actor = None if acting_user.id == deleted_id else acting_user
                record_audit_log(
                    user=log_actor,
                    action="USER_ADMIN_DELETED",
                    entity_type="USER",
                    entity_id=deleted_id,
                    description=(
                        f"Superuser '{acting_user.username}' deleted user '{deleted_username}' "
                        "via Django Admin bulk action."
                    ),
                    metadata={
                        "target_username": deleted_username,
                        "before": before_state,
                        "after": None,
                    },
                )

    def user_change_password(self, request, id, form_url=""):
        self._require_superuser(request)
        target_user = self.get_object(request, unquote(id))
        if request.method != "POST" or target_user is None:
            return super().user_change_password(request, id, form_url=form_url)

        old_hash = target_user.password
        had_usable_before = target_user.has_usable_password()
        with transaction.atomic():
            response = super().user_change_password(request, id, form_url=form_url)
            target_user.refresh_from_db()
            if target_user.password != old_hash:
                Token.objects.filter(user=target_user).delete()
                record_audit_log(
                    user=request.user,
                    action="USER_ADMIN_PASSWORD_CHANGED",
                    entity_type="USER",
                    entity_id=target_user.id,
                    description=(
                        f"Superuser '{request.user.username}' updated password credentials for "
                        f"user '{target_user.username}' via Django Admin."
                    ),
                    metadata={
                        "target_username": target_user.username,
                        "before": {"has_usable_password": had_usable_before},
                        "after": {"has_usable_password": target_user.has_usable_password()},
                    },
                )
            return response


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
