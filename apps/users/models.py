"""Database models for custom users and immutable audit logs."""

from django.conf import settings
from django.contrib.auth.models import AbstractUser, UserManager
from django.core.exceptions import ValidationError
from django.db import models


class CustomUserManager(UserManager):
    """Manager that normalizes emails and assigns default roles safely."""

    @staticmethod
    def _clean_required_email(email: str | None) -> str:
        """Validate and normalize a required email address to lowercase."""
        if not email or not email.strip():
            raise ValueError("Users must have a valid email address.")
        return UserManager.normalize_email(email).strip().lower()

    def create_user(
        self,
        username: str,
        email: str | None = None,
        password: str | None = None,
        **extra_fields,
    ):
        """Create and save a standard application user (defaults to FINANCE)."""
        cleaned_email = self._clean_required_email(email)
        extra_fields.setdefault("role", User.Role.FINANCE)
        return super().create_user(
            username=username,
            email=cleaned_email,
            password=password,
            **extra_fields,
        )

    def create_superuser(
        self,
        username: str,
        email: str | None = None,
        password: str | None = None,
        **extra_fields,
    ):
        """Create and save a superuser with ADMIN role."""
        cleaned_email = self._clean_required_email(email)
        extra_fields["role"] = User.Role.ADMIN
        return super().create_superuser(
            username=username,
            email=cleaned_email,
            password=password,
            **extra_fields,
        )


class User(AbstractUser):
    """Custom system user with ADMIN or FINANCE role and unique email."""

    class Role(models.TextChoices):
        ADMIN = "ADMIN", "Admin"
        FINANCE = "FINANCE", "Finance"

    email = models.EmailField(unique=True)
    role = models.CharField(
        max_length=20,
        choices=Role.choices,
        default=Role.FINANCE,
    )

    objects = CustomUserManager()

    REQUIRED_FIELDS = ["email"]

    class Meta:
        db_table = "users"
        ordering = ["id"]
        indexes = [
            models.Index(fields=["role"], name="users_role_idx"),
            models.Index(fields=["is_active"], name="users_is_active_idx"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(role__in=["ADMIN", "FINANCE"]),
                name="users_valid_role",
            ),
        ]

    def clean(self) -> None:
        """Normalize email to lowercase and validate role before saving."""
        super().clean()
        if self.email:
            self.email = self.email.strip().lower()
        if self.role not in (self.Role.ADMIN, self.Role.FINANCE):
            raise ValidationError({"role": "Role must be ADMIN or FINANCE."})

    def save(self, *args, **kwargs) -> None:
        """Ensure email is always stored in normalized lowercase form."""
        if self.email:
            self.email = self.email.strip().lower()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.username} ({self.role})"


class AuditLog(models.Model):
    """Immutable audit trail entry for security and financial operations."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="audit_logs",
    )
    action = models.CharField(max_length=100, db_index=True)
    entity_type = models.CharField(max_length=50, db_index=True)
    entity_id = models.CharField(max_length=64, blank=True, default="", db_index=True)
    description = models.TextField()
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        db_table = "audit_logs"
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(
                fields=["entity_type", "entity_id"],
                name="audit_logs_entity_idx",
            ),
            models.Index(
                fields=["action", "created_at"],
                name="audit_logs_action_date_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.action} ({self.entity_type}:{self.entity_id})"
