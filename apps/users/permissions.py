"""Role-based DRF permission classes for ADMIN and FINANCE users."""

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
