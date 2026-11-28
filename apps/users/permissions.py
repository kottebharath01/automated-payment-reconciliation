"""Role-based DRF permission classes for ADMIN and FINANCE users."""

from rest_framework.permissions import BasePermission

from apps.users.models import User


def _has_active_role(user, allowed_roles: tuple[str, ...]) -> bool:
    """Return True if user is authenticated, active, and holds an allowed role."""
    return bool(
        user
        and user.is_authenticated
        and user.is_active
        and user.role in allowed_roles
    )


class IsAdminRole(BasePermission):
    """Allow access only to active authenticated users with the ADMIN role."""

    message = "Only active ADMIN users are authorized to perform this action."

    def has_permission(self, request, view) -> bool:
        return _has_active_role(request.user, (User.Role.ADMIN,))


class IsAdminOrFinanceRole(BasePermission):
    """Allow access to active authenticated users with ADMIN or FINANCE role."""

    message = "Only active ADMIN or FINANCE users are authorized to access this resource."

    def has_permission(self, request, view) -> bool:
        return _has_active_role(request.user, (User.Role.ADMIN, User.Role.FINANCE))
