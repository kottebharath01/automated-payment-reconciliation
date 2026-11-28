"""Business logic services for authentication and user management."""

import logging

from django.contrib.auth import authenticate
from django.contrib.auth.models import update_last_login
from django.db import transaction
from rest_framework.authtoken.models import Token
from rest_framework.exceptions import AuthenticationFailed, ValidationError

from apps.users.audit_services import record_audit_log
from apps.users.models import User

logger = logging.getLogger(__name__)


def authenticate_and_get_token(*, username: str, password: str) -> tuple[User, Token]:
    """
    Authenticate an active user and return their DRF authentication token.

    Never logs passwords or token values.
    """
    user = authenticate(username=username, password=password)
    if user is None or not user.is_active:
        logger.warning("Failed login attempt for username='%s'.", username)
        raise AuthenticationFailed("Invalid credentials or inactive user account.")

    with transaction.atomic():
        token, _ = Token.objects.get_or_create(user=user)
        update_last_login(None, user)
        record_audit_log(
            user=user,
            action="USER_LOGIN",
            entity_type="USER",
            entity_id=user.id,
            description=f"User '{user.username}' logged in.",
            metadata={"role": user.role},
        )

    logger.info("User '%s' (role=%s) logged in.", user.username, user.role)
    return user, token


def logout_user(*, user: User) -> None:
    """Revoke the user's active DRF token and record a logout audit event."""
    with transaction.atomic():
        Token.objects.filter(user=user).delete()
        record_audit_log(
            user=user,
            action="USER_LOGOUT",
            entity_type="USER",
            entity_id=user.id,
            description=f"User '{user.username}' logged out.",
            metadata={"role": user.role},
        )
    logger.info("User '%s' logged out.", user.username)


def create_finance_user(*, acting_admin: User, validated_data: dict) -> User:
    """Create a new FINANCE user with hashed password and audit entry."""
    with transaction.atomic():
        new_user = User.objects.create_user(
            username=validated_data["username"],
            email=validated_data["email"],
            password=validated_data["password"],
            first_name=validated_data.get("first_name", ""),
            last_name=validated_data.get("last_name", ""),
            role=User.Role.FINANCE,
            is_staff=False,
            is_superuser=False,
        )
        record_audit_log(
            user=acting_admin,
            action="USER_CREATED",
            entity_type="USER",
            entity_id=new_user.id,
            description=f"Admin '{acting_admin.username}' created FINANCE user '{new_user.username}'.",
            metadata={"created_username": new_user.username, "role": new_user.role},
        )

    logger.info(
        "Admin '%s' created FINANCE user '%s' (id=%s).",
        acting_admin.username,
        new_user.username,
        new_user.id,
    )
    return new_user


def update_user_profile(*, acting_admin: User, target_user: User, validated_data: dict) -> User:
    """Update permitted profile fields on an existing user and record audit log."""
    allowed_fields = ("first_name", "last_name", "email")
    changed_fields: list[str] = []

    for field in allowed_fields:
        if field in validated_data:
            new_value = validated_data[field]
            if field == "email" and new_value:
                new_value = new_value.strip().lower()
            if getattr(target_user, field) != new_value:
                setattr(target_user, field, new_value)
                changed_fields.append(field)

    if not changed_fields:
        return target_user

    with transaction.atomic():
        target_user.save(update_fields=changed_fields)
        record_audit_log(
            user=acting_admin,
            action="USER_UPDATED",
            entity_type="USER",
            entity_id=target_user.id,
            description=f"Admin '{acting_admin.username}' updated user '{target_user.username}'.",
            metadata={"updated_fields": changed_fields},
        )

    logger.info(
        "Admin '%s' updated user '%s' fields=%s.",
        acting_admin.username,
        target_user.username,
        changed_fields,
    )
    return target_user


def set_user_active_status(
    *, acting_admin: User, target_user: User, is_active: bool
) -> User:
    """Activate or deactivate a user account, revoking tokens on deactivation."""
    if not is_active and acting_admin.id == target_user.id:
        raise ValidationError({"detail": "You cannot deactivate your own account."})

    if target_user.is_active == is_active:
        state_label = "active" if is_active else "inactive"
        raise ValidationError({"detail": f"User '{target_user.username}' is already {state_label}."})

    action = "USER_ACTIVATED" if is_active else "USER_DEACTIVATED"
    verb = "activated" if is_active else "deactivated"

    with transaction.atomic():
        target_user.is_active = is_active
        target_user.save(update_fields=["is_active"])
        if not is_active:
            Token.objects.filter(user=target_user).delete()
        record_audit_log(
            user=acting_admin,
            action=action,
            entity_type="USER",
            entity_id=target_user.id,
            description=f"Admin '{acting_admin.username}' {verb} user '{target_user.username}'.",
            metadata={"target_username": target_user.username, "is_active": is_active},
        )

    logger.info(
        "Admin '%s' %s user '%s' (id=%s).",
        acting_admin.username,
        verb,
        target_user.username,
        target_user.id,
    )
    return target_user
