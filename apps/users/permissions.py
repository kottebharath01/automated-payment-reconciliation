"""Role-based DRF permission classes and actor validation helpers for ADMIN and FINANCE users."""

from typing import Any

from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import SAFE_METHODS, BasePermission

from apps.users.models import User


def _has_active_role(user, allowed_roles: tuple[str, ...]) -> bool:
    """Return True if user is authenticated, active, and holds an allowed role."""
    return bool(
        user
        and getattr(user, "is_authenticated", False)
        and getattr(user, "is_active", False)
        and getattr(user, "role", None) in allowed_roles
    )


def extract_valid_actor_pk(actor: Any, *, message: str) -> Any:
    """Validate basic actor preconditions and return the persisted User primary key."""
    if (
        actor is None
        or not isinstance(actor, User)
        or not getattr(actor, "is_authenticated", False)
    ):
        raise PermissionDenied(message)

    actor_pk = getattr(actor, "pk", None)
    if actor_pk is None:
        raise PermissionDenied(message)
    return actor_pk


def validate_actor_record(
    actor: User | None,
    *,
    allowed_roles: tuple[str, ...],
    message: str,
) -> User:
    """Verify a fresh database User record exists, is active, and holds an allowed role."""
    if not _has_active_role(actor, allowed_roles):
        raise PermissionDenied(message)
    return actor


def require_active_user_actor(
    actor: Any,
    *,
    allowed_roles: tuple[str, ...],
    message: str,
    lock: bool = False,
) -> User:
    """Fetch and validate an acting user's current database record (optionally FOR UPDATE)."""
    actor_pk = extract_valid_actor_pk(actor, message=message)
    queryset = User.objects.select_for_update() if lock else User.objects
    current_actor = queryset.filter(pk=actor_pk).first()
    return validate_actor_record(
        current_actor,
        allowed_roles=allowed_roles,
        message=message,
    )


def can_manage_target_user(acting_user, target_user) -> bool:
    """Return True unless a non-superuser attempts to modify a superuser account."""
    if getattr(target_user, "is_superuser", False):
        return bool(
            acting_user
            and getattr(acting_user, "is_authenticated", False)
            and getattr(acting_user, "is_active", False)
            and getattr(acting_user, "is_superuser", False)
        )
    return True


class IsAdminRole(BasePermission):
    """Allow access only to active authenticated users with the ADMIN role."""

    message = "Only active ADMIN users are authorized to perform this action."

    def has_permission(self, request, view) -> bool:
        return _has_active_role(request.user, (User.Role.ADMIN,))


class CanManageTargetUser(BasePermission):
    """Restrict modifications of superuser accounts strictly to active superusers."""

    message = (
        "Only active superusers are authorized to modify or change the status "
        "of a superuser account."
    )

    def has_object_permission(self, request, view, obj) -> bool:
        if request.method in SAFE_METHODS:
            return True
        return can_manage_target_user(request.user, obj)


class IsAdminOrFinanceRole(BasePermission):
    """Allow access to active authenticated users with ADMIN or FINANCE role."""

    message = "Only active ADMIN or FINANCE users are authorized to access this resource."

    def has_permission(self, request, view) -> bool:
        return _has_active_role(request.user, (User.Role.ADMIN, User.Role.FINANCE))
