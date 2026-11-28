"""Serializers for authentication and user management APIs."""

from django.contrib.auth.password_validation import validate_password
from rest_framework import serializers

from apps.users.models import User


class LoginSerializer(serializers.Serializer):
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


class CreateFinanceUserSerializer(serializers.Serializer):
    """Validate input for creating a new FINANCE user account."""

    username = serializers.CharField(max_length=150)
    email = serializers.EmailField()
    password = serializers.CharField(write_only=True, trim_whitespace=False)
    first_name = serializers.CharField(max_length=150, required=False, allow_blank=True, default="")
    last_name = serializers.CharField(max_length=150, required=False, allow_blank=True, default="")

    def validate(self, attrs: dict) -> dict:
        """Reject attempts to assign restricted roles or admin flags via API."""
        restricted_fields = {"role", "is_staff", "is_superuser", "is_active"}
        provided_restricted = restricted_fields.intersection(self.initial_data.keys())
        if provided_restricted:
            raise serializers.ValidationError(
                "Only FINANCE user attributes may be provided; role and privilege flags cannot be set here."
            )
        return attrs

    def validate_username(self, value: str) -> str:
        """Ensure username is non-empty and unique."""
        cleaned = value.strip()
        if not cleaned:
            raise serializers.ValidationError("Username cannot be blank.")
        if User.objects.filter(username=cleaned).exists():
            raise serializers.ValidationError("A user with this username already exists.")
        return cleaned

    def validate_email(self, value: str) -> str:
        """Normalize email to lowercase and enforce uniqueness."""
        normalized = value.strip().lower()
        if User.objects.filter(email=normalized).exists():
            raise serializers.ValidationError("A user with this email already exists.")
        return normalized

    def validate_password(self, value: str) -> str:
        """Validate password against Django's configured password validators."""
        validate_password(value)
        return value


class UpdateUserSerializer(serializers.ModelSerializer):
    """Validate permitted profile updates for an existing user."""

    class Meta:
        model = User
        fields = ["email", "first_name", "last_name"]

    def validate(self, attrs: dict) -> dict:
        """Prevent modifying restricted privilege, identity, or password fields here."""
        disallowed = {"role", "is_staff", "is_superuser", "is_active", "username", "password"}
        attempted = disallowed.intersection(self.initial_data.keys())
        if attempted:
            raise serializers.ValidationError(
                f"Fields not permitted for update on this endpoint: {', '.join(sorted(attempted))}."
            )
        return attrs

    def validate_email(self, value: str) -> str:
        """Normalize email to lowercase and ensure uniqueness across other users."""
        normalized = value.strip().lower()
        queryset = User.objects.filter(email=normalized)
        if self.instance is not None:
            queryset = queryset.exclude(pk=self.instance.pk)
        if queryset.exists():
            raise serializers.ValidationError("A user with this email already exists.")
        return normalized
