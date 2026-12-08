"""Business logic services for authentication and user management."""

import logging
from typing import Any

from django.contrib.auth import authenticate
from django.contrib.auth.models import update_last_login
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from psycopg import errors as psycopg_errors
from rest_framework.authtoken.models import Token
from rest_framework.exceptions import AuthenticationFailed, PermissionDenied, ValidationError

from apps.users.audit_services import record_audit_log
from apps.users.models import User
from apps.users.permissions import (
    CanManageTargetUser,
    IsAdminRole,
    _has_active_role,
    can_manage_target_user,
)

logger = logging.getLogger(__name__)

USER_UNIQUE_CONSTRAINT_ERRORS = {
    "users_username_key": ("username", "A user with this username already exists."),
    "users_email_key": ("email", "A user with this email already exists."),
}


def _extract_valid_actor_pk(acting_admin: Any) -> Any:
    """Validate basic actor preconditions and return the persisted User primary key."""
    if (
        acting_admin is None
        or not isinstance(acting_admin, User)
        or not getattr(acting_admin, "is_authenticated", False)
    ):
        raise PermissionDenied(IsAdminRole.message)

    actor_pk = getattr(acting_admin, "pk", None)
    if actor_pk is None:
        raise PermissionDenied(IsAdminRole.message)
    return actor_pk


def _validate_admin_record(actor: User | None) -> User:
    """Verify a fresh database User record is active and holds the ADMIN role."""
    if not _has_active_role(actor, (User.Role.ADMIN,)):
        raise PermissionDenied(IsAdminRole.message)
    return actor


def _require_admin_actor(acting_admin: Any, *, lock: bool = False) -> User:
    """Fetch and validate the acting ADMIN user's current database record."""
    actor_pk = _extract_valid_actor_pk(acting_admin)
    queryset = User.objects.select_for_update() if lock else User.objects
    current_actor = queryset.filter(pk=actor_pk).first()
    return _validate_admin_record(current_actor)


def _lock_admin_actor_and_target(
    *, acting_admin: Any, target_user: User
) -> tuple[User, User]:
    """Lock actor and target User rows in PK order inside atomic(), validating the actor."""
    actor_pk = _extract_valid_actor_pk(acting_admin)
    target_pk = getattr(target_user, "pk", None)
    if target_pk is None:
        _require_admin_actor(acting_admin, lock=True)
        raise User.DoesNotExist("Target user does not exist.")

    lock_pks = sorted({actor_pk, target_pk})
    locked_users = {
        user.pk: user
        for user in User.objects.select_for_update().filter(pk__in=lock_pks).order_by("pk")
    }
    validated_admin = _validate_admin_record(locked_users.get(actor_pk))
    locked_target = locked_users.get(target_pk)
    if locked_target is None:
        raise User.DoesNotExist("User matching query does not exist.")
    return validated_admin, locked_target


def _to_drf_validation_error(exc: DjangoValidationError) -> ValidationError:
    """Convert a Django ValidationError into a structured DRF ValidationError."""
    if hasattr(exc, "message_dict"):
        return ValidationError(exc.message_dict)
    return ValidationError({"detail": exc.messages})


def _raise_if_user_unique_violation(exc: IntegrityError) -> None:
    """Map known PostgreSQL UniqueViolation constraints on users to HTTP 400 field errors."""
    cause = getattr(exc, "__cause__", None)
    if cause is None:
        return
    sqlstate = getattr(cause, "sqlstate", None)
    if not isinstance(cause, psycopg_errors.UniqueViolation) or sqlstate != "23505":
        return
    diag = getattr(cause, "diag", None)
    constraint_name = getattr(diag, "constraint_name", None) if diag is not None else None
    mapped = USER_UNIQUE_CONSTRAINT_ERRORS.get(constraint_name)
    if mapped is not None:
        field_name, message = mapped
        raise ValidationError({field_name: [message]}) from exc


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
    """Create a new FINANCE user preserving manager invariants and concurrency safety."""
    _require_admin_actor(acting_admin)
    raw_username = validated_data.get("username")
    if not isinstance(raw_username, str) or not raw_username.strip():
        raise ValidationError({"username": ["Username cannot be blank."]})
    cleaned_username = User.normalize_username(raw_username.strip())

    raw_email = validated_data.get("email")
    if not isinstance(raw_email, str) or not raw_email.strip():
        raise ValidationError({"email": ["Users must have a valid email address."]})
    try:
        cleaned_email = User.objects._clean_required_email(raw_email)
    except ValueError as exc:
        raise ValidationError({"email": [str(exc)]}) from exc

    raw_password = validated_data.get("password")
    if not isinstance(raw_password, str) or not raw_password:
        raise ValidationError({"password": ["Password cannot be blank."]})

    first_name = validated_data.get("first_name", "")
    last_name = validated_data.get("last_name", "")

    candidate = User(
        username=cleaned_username,
        email=cleaned_email,
        first_name=first_name,
        last_name=last_name,
        role=User.Role.FINANCE,
        is_staff=False,
        is_superuser=False,
    )
    try:
        # Password is validated separately and hashed once inside create_user().
        candidate.full_clean(exclude=["password"], validate_unique=False)
    except DjangoValidationError as exc:
        raise _to_drf_validation_error(exc) from exc

    # Catch IntegrityError outside transaction.atomic() so failed inserts roll back cleanly.
    try:
        with transaction.atomic():
            validated_admin = _require_admin_actor(acting_admin, lock=True)
            new_user = User.objects.create_user(
                username=cleaned_username,
                email=cleaned_email,
                password=raw_password,
                first_name=first_name,
                last_name=last_name,
                role=User.Role.FINANCE,
                is_staff=False,
                is_superuser=False,
            )
            record_audit_log(
                user=validated_admin,
                action="USER_CREATED",
                entity_type="USER",
                entity_id=new_user.id,
                description=f"Admin '{validated_admin.username}' created FINANCE user '{new_user.username}'.",
                metadata={"created_username": new_user.username, "role": new_user.role},
            )
    except IntegrityError as exc:
        _raise_if_user_unique_violation(exc)
        raise

    logger.info(
        "Admin '%s' created FINANCE user '%s' (id=%s).",
        validated_admin.username,
        new_user.username,
        new_user.id,
    )
    return new_user


def update_user_profile(*, acting_admin: User, target_user: User, validated_data: dict) -> User:
    """Update permitted profile fields with row locking, model validation, and audit logging."""
    _extract_valid_actor_pk(acting_admin)
    try:
        with transaction.atomic():
            validated_admin, locked_user = _lock_admin_actor_and_target(
                acting_admin=acting_admin,
                target_user=target_user,
            )
            if not can_manage_target_user(validated_admin, locked_user):
                raise PermissionDenied(CanManageTargetUser.message)
            changed_fields: list[str] = []

            for field in ("first_name", "last_name", "email"):
                if field not in validated_data:
                    continue
                new_value = validated_data[field]
                if field == "email":
                    if not isinstance(new_value, str) or not new_value.strip():
                        raise ValidationError(
                            {"email": ["Users must have a valid email address."]}
                        )
                    new_value = User.objects._clean_required_email(new_value)
                if getattr(locked_user, field) != new_value:
                    setattr(locked_user, field, new_value)
                    changed_fields.append(field)

            if not changed_fields:
                return locked_user

            try:
                locked_user.full_clean(validate_unique=False)
            except DjangoValidationError as exc:
                raise _to_drf_validation_error(exc) from exc

            locked_user.save(update_fields=changed_fields)
            record_audit_log(
                user=validated_admin,
                action="USER_UPDATED",
                entity_type="USER",
                entity_id=locked_user.id,
                description=f"Admin '{validated_admin.username}' updated user '{locked_user.username}'.",
                metadata={"updated_fields": changed_fields},
            )
    except IntegrityError as exc:
        _raise_if_user_unique_violation(exc)
        raise

    logger.info(
        "Admin '%s' updated user '%s' fields=%s.",
        validated_admin.username,
        locked_user.username,
        changed_fields,
    )
    return locked_user


def get_users_queryset(
    *,
    role: Any = None,
    is_active: Any = None,
):
    """Return filtered User queryset with strict role and is_active query validation."""
    queryset = User.objects.all().order_by("id")

    if role is not None:
        if not isinstance(role, str) or not role.strip():
            allowed_display = ", ".join(User.Role.values)
            raise ValidationError({"role": f"role must be one of: {allowed_display}."})
        normalized_role = role.strip().upper()
        if normalized_role not in User.Role.values:
            allowed_display = ", ".join(User.Role.values)
            raise ValidationError({"role": f"role must be one of: {allowed_display}."})
        queryset = queryset.filter(role=normalized_role)

    if is_active is not None:
        if isinstance(is_active, bool):
            parsed_active = is_active
        elif isinstance(is_active, str):
            normalized = is_active.strip().lower()
            if normalized in ("true", "1"):
                parsed_active = True
            elif normalized in ("false", "0"):
                parsed_active = False
            else:
                raise ValidationError(
                    {"is_active": "is_active must be one of: true, false, 1, 0."}
                )
        else:
            raise ValidationError(
                {"is_active": "is_active must be one of: true, false, 1, 0."}
            )
        queryset = queryset.filter(is_active=parsed_active)

    return queryset


def set_user_active_status(
    *, acting_admin: User, target_user: User, is_active: bool
) -> User:
    """Activate or deactivate a user account safely under row lock, revoking tokens on deactivation."""
    _extract_valid_actor_pk(acting_admin)

    action = "USER_ACTIVATED" if is_active else "USER_DEACTIVATED"
    verb = "activated" if is_active else "deactivated"

    with transaction.atomic():
        validated_admin, locked_user = _lock_admin_actor_and_target(
            acting_admin=acting_admin,
            target_user=target_user,
        )
        if not can_manage_target_user(validated_admin, locked_user):
            raise PermissionDenied(CanManageTargetUser.message)

        if not is_active and validated_admin.id == locked_user.id:
            raise ValidationError({"detail": "You cannot deactivate your own account."})

        if locked_user.is_active == is_active:
            state_label = "active" if is_active else "inactive"
            raise ValidationError(
                {"detail": f"User '{locked_user.username}' is already {state_label}."}
            )

        locked_user.is_active = is_active
        locked_user.save(update_fields=["is_active"])
        if not is_active:
            Token.objects.filter(user=locked_user).delete()
        record_audit_log(
            user=validated_admin,
            action=action,
            entity_type="USER",
            entity_id=locked_user.id,
            description=f"Admin '{validated_admin.username}' {verb} user '{locked_user.username}'.",
            metadata={"target_username": locked_user.username, "is_active": is_active},
        )

    logger.info(
        "Admin '%s' %s user '%s' (id=%s).",
        validated_admin.username,
        verb,
        locked_user.username,
        locked_user.id,
    )
    return locked_user
