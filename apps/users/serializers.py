"""Serializers for authentication and user management APIs."""

from collections.abc import Mapping

from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import serializers

from apps.users.models import User


class _RejectUnknownFieldsMixin:
    """Reject any input keys not declared as serializer fields."""

    def validate(self, attrs: dict) -> dict:
        attrs = super().validate(attrs)
        if isinstance(self.initial_data, Mapping):
            unknown_fields = sorted(set(self.initial_data.keys()) - set(self.fields.keys()))
            if unknown_fields:
                raise serializers.ValidationError(
                    f"Unsupported field(s) provided: {', '.join(unknown_fields)}."
                )
        return attrs


class LoginSerializer(_RejectUnknownFieldsMixin, serializers.Serializer):
    """Validate username and password for token login."""

    username = serializers.CharField(max_length=150)
    password = serializers.CharField(write_only=True, trim_whitespace=False)


class UserSummarySerializer(serializers.ModelSerializer):
    """Read-only representation of user accounts returned by APIs."""

    class Meta:
        model = User
        fields = [
            "id",
            "username",
            "email",
            "first_name",
            "last_name",
            "role",
            "is_active",
            "date_joined",
        ]
        read_only_fields = fields


class CreateFinanceUserSerializer(_RejectUnknownFieldsMixin, serializers.Serializer):
    """Validate input for creating a new FINANCE user account."""

    username = serializers.CharField(max_length=150)
    email = serializers.EmailField()
    password = serializers.CharField(write_only=True, trim_whitespace=False)
    first_name = serializers.CharField(max_length=150, required=False, allow_blank=True, default="")
    last_name = serializers.CharField(max_length=150, required=False, allow_blank=True, default="")

    def validate(self, attrs: dict) -> dict:
        """Reject restricted roles/flags, reject unknown fields, and validate password."""
        restricted_fields = {"role", "is_staff", "is_superuser", "is_active"}
        if isinstance(self.initial_data, Mapping):
            provided_restricted = restricted_fields.intersection(self.initial_data.keys())
            if provided_restricted:
                raise serializers.ValidationError(
                    "Only FINANCE user attributes may be provided; role and privilege flags cannot be set here."
                )

        attrs = super().validate(attrs)

        candidate_user = User(
            username=attrs["username"],
            email=attrs["email"],
            first_name=attrs.get("first_name", ""),
            last_name=attrs.get("last_name", ""),
        )
        try:
            validate_password(attrs["password"], user=candidate_user)
        except DjangoValidationError as exc:
            raise serializers.ValidationError({"password": list(exc.messages)}) from exc

        return attrs

    def validate_username(self, value: str) -> str:
        """Strip, NFKC-normalize, enforce max length, and ensure username uniqueness."""
        cleaned = value.strip()
        if not cleaned:
            raise serializers.ValidationError("Username cannot be blank.")

        normalized = User.normalize_username(cleaned)
        max_length = User._meta.get_field("username").max_length
        if max_length is not None and len(normalized) > max_length:
            raise serializers.ValidationError(
                f"Ensure this field has no more than {max_length} characters."
            )

        if User.objects.filter(username=normalized).exists():
            raise serializers.ValidationError("A user with this username already exists.")
        return normalized

    def validate_email(self, value: str) -> str:
        """Normalize email to lowercase and enforce uniqueness."""
        normalized = value.strip().lower()
        if User.objects.filter(email=normalized).exists():
            raise serializers.ValidationError("A user with this email already exists.")
        return normalized


class UpdateUserSerializer(_RejectUnknownFieldsMixin, serializers.ModelSerializer):
    """Validate permitted profile updates for an existing user."""

    class Meta:
        model = User
        fields = ["email", "first_name", "last_name"]

    def validate(self, attrs: dict) -> dict:
        """Prevent modifying restricted privilege, identity, password, or unknown fields."""
        disallowed = {"role", "is_staff", "is_superuser", "is_active", "username", "password"}
        if isinstance(self.initial_data, Mapping):
            attempted = disallowed.intersection(self.initial_data.keys())
            if attempted:
                raise serializers.ValidationError(
                    f"Fields not permitted for update on this endpoint: {', '.join(sorted(attempted))}."
                )
        return super().validate(attrs)

    def validate_email(self, value: str) -> str:
        """Normalize email to lowercase and ensure uniqueness across other users."""
        normalized = value.strip().lower()
        queryset = User.objects.filter(email=normalized)
        if self.instance is not None:
            queryset = queryset.exclude(pk=self.instance.pk)
        if queryset.exists():
            raise serializers.ValidationError("A user with this email already exists.")
        return normalized
