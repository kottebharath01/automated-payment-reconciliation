"""Automated tests for custom User model, AuditLog, authentication, and permissions."""

from contextlib import contextmanager
import copy
import io
import json
import threading
import urllib.error
import urllib.request
from unittest.mock import patch

from django.conf import settings
from django.contrib.admin.sites import AdminSite
from django.contrib.auth.models import Group, Permission
from django.core.cache import cache
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, connections, transaction
from django.test import (
    LiveServerTestCase,
    RequestFactory,
    TestCase,
    TransactionTestCase,
    override_settings,
)
from django.urls import reverse
from django.utils import timezone as dj_timezone
from rest_framework import status
from rest_framework.authtoken.models import Token
from rest_framework.exceptions import ParseError, ValidationError as DRFValidationError
from rest_framework.test import APITestCase
from rest_framework.throttling import SimpleRateThrottle

from apps.payments.parsers import BoundedJSONParser
from apps.users.admin import AuditLogAdmin, CustomUserAdmin
from apps.users.audit_services import record_audit_log
from apps.users.models import AuditLog, User
from apps.users.permissions import IsAdminOrFinanceRole
from apps.users.services import create_finance_user, update_user_profile


class UserModelAndAuditLogTests(TestCase):
    """Verify User model constraints, password hashing, and AuditLog behavior."""

    def test_create_finance_user_hashes_password_and_normalizes_email(self) -> None:
        """create_user defaults to FINANCE, hashes password, and lowercases email."""
        user = User.objects.create_user(
            username="finance_one",
            email="FinOne@Example.COM",
            password="ComplexPassword#2026",
        )
        self.assertEqual(user.role, User.Role.FINANCE)
        self.assertEqual(user.email, "finone@example.com")
        self.assertFalse(user.is_staff)
        self.assertFalse(user.is_superuser)
        self.assertNotEqual(user.password, "ComplexPassword#2026")
        self.assertTrue(user.check_password("ComplexPassword#2026"))

    def test_create_superuser_assigns_admin_role(self) -> None:
        """create_superuser sets ADMIN role and staff/superuser flags."""
        admin = User.objects.create_superuser(
            username="root_admin",
            email="Admin@Example.COM",
            password="AdminStrongPassword#2026",
        )
        self.assertEqual(admin.role, User.Role.ADMIN)
        self.assertEqual(admin.email, "admin@example.com")
        self.assertTrue(admin.is_staff)
        self.assertTrue(admin.is_superuser)

    def test_create_user_requires_non_empty_email(self) -> None:
        """Creating a user without an email raises ValueError."""
        with self.assertRaises(ValueError):
            User.objects.create_user(
                username="no_email_user",
                email="   ",
                password="ComplexPassword#2026",
            )

    def test_case_insensitive_email_uniqueness_enforced(self) -> None:
        """Normalized email prevents case-variant duplicate accounts."""
        User.objects.create_user(
            username="user_a",
            email="shared@example.com",
            password="ComplexPassword#2026",
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                User.objects.create_user(
                    username="user_b",
                    email="SHARED@EXAMPLE.COM",
                    password="ComplexPassword#2026",
                )

    def test_invalid_role_blocked_by_clean_and_db_constraint(self) -> None:
        """Database CheckConstraint and model clean() reject invalid roles."""
        bad_user = User(
            username="bad_role",
            email="badrole@example.com",
            role="SUPER_FINANCE",
        )
        bad_user.set_password("ComplexPassword#2026")
        with self.assertRaises(ValidationError):
            bad_user.full_clean()

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                bad_user.save()

    def test_audit_log_survives_user_deletion_with_set_null(self) -> None:
        """Deleting a user sets AuditLog.user to NULL and preserves the record."""
        user = User.objects.create_user(
            username="temp_actor",
            email="temp@example.com",
            password="ComplexPassword#2026",
        )
        log = record_audit_log(
            user=user,
            action="TEST_ACTION",
            entity_type="USER",
            entity_id=user.id,
            description="Recorded test audit log.",
        )
        user.delete()
        log.refresh_from_db()
        self.assertIsNone(log.user)
        self.assertEqual(log.action, "TEST_ACTION")

    def test_record_audit_log_redacts_sensitive_metadata(self) -> None:
        """Sensitive keys in nested metadata are redacted automatically."""
        log = record_audit_log(
            user=None,
            action="SENSITIVE_CHECK",
            entity_type="USER",
            entity_id="",
            description="Metadata redaction check.",
            metadata={
                "password": "secret-value",
                "nested": {"token": "abc123", "safe_key": "ok"},
                "items": [{"authorization": "Bearer xyz"}],
            },
        )
        self.assertEqual(log.metadata["password"], "[REDACTED]")
        self.assertEqual(log.metadata["nested"]["token"], "[REDACTED]")
        self.assertEqual(log.metadata["nested"]["safe_key"], "ok")
        self.assertEqual(log.metadata["items"][0]["authorization"], "[REDACTED]")

    def test_audit_log_admin_is_strictly_read_only(self) -> None:
        """Authorized staff can view AuditLog; unauthorized staff cannot; writes always disabled."""
        superuser_admin = User.objects.create_superuser(
            username="audit_admin",
            email="audit_admin@example.com",
            password="AdminStrongPassword#2026",
        )
        view_staff = User.objects.create_user(
            username="audit_viewer",
            email="audit_viewer@example.com",
            password="StaffStrongPassword#2026",
            role=User.Role.ADMIN,
            is_staff=True,
        )
        view_perm = Permission.objects.get(codename="view_auditlog")
        view_staff.user_permissions.add(view_perm)

        unauthorized_staff = User.objects.create_user(
            username="unauth_staff",
            email="unauth_staff@example.com",
            password="StaffStrongPassword#2026",
            role=User.Role.ADMIN,
            is_staff=True,
        )
        finance_user = User.objects.create_user(
            username="plain_finance",
            email="plain_finance@example.com",
            password="FinanceStrongPassword#2026",
        )

        model_admin = AuditLogAdmin(AuditLog, AdminSite())
        factory = RequestFactory()

        for authorized_user in (superuser_admin, view_staff):
            req = factory.get("/admin/users/auditlog/")
            req.user = authorized_user
            self.assertTrue(model_admin.has_view_permission(req))
            self.assertFalse(model_admin.has_add_permission(req))
            self.assertFalse(model_admin.has_change_permission(req))
            self.assertFalse(model_admin.has_delete_permission(req))

        for denied_user in (unauthorized_staff, finance_user):
            req = factory.get("/admin/users/auditlog/")
            req.user = denied_user
            self.assertFalse(model_admin.has_view_permission(req))
            self.assertFalse(model_admin.has_add_permission(req))
            self.assertFalse(model_admin.has_change_permission(req))
            self.assertFalse(model_admin.has_delete_permission(req))

    def test_is_admin_or_finance_permission_allows_both_active_roles(self) -> None:
        """IsAdminOrFinanceRole allows active ADMIN/FINANCE and blocks inactive users."""
        admin_user = User.objects.create_superuser(
            username="perm_admin",
            email="perm_admin@example.com",
            password="AdminStrongPassword#2026",
        )
        finance_user = User.objects.create_user(
            username="perm_finance",
            email="perm_finance@example.com",
            password="FinanceStrongPassword#2026",
        )
        permission = IsAdminOrFinanceRole()
        factory = RequestFactory()

        for user in (admin_user, finance_user):
            req = factory.get("/")
            req.user = user
            self.assertTrue(permission.has_permission(req, None))

        finance_user.is_active = False
        req_inactive = factory.get("/")
        req_inactive.user = finance_user
        self.assertFalse(permission.has_permission(req_inactive, None))


@override_settings(
    SECURE_SSL_REDIRECT=False,
    SESSION_COOKIE_SECURE=False,
    CSRF_COOKIE_SECURE=False,
)
class AuthenticationAPITests(APITestCase):
    """Verify login, logout, token revocation, and current user APIs."""

    def setUp(self) -> None:
        cache.clear()
        self.admin_user = User.objects.create_superuser(
            username="admin_user",
            email="admin_user@example.com",
            password="AdminStrongPassword#2026",
        )
        self.finance_user = User.objects.create_user(
            username="finance_user",
            email="finance_user@example.com",
            password="FinanceStrongPassword#2026",
            first_name="Asha",
            last_name="Rao",
        )

    def tearDown(self) -> None:
        cache.clear()

    def test_login_success_returns_token_and_creates_audit_log(self) -> None:
        """Valid login returns DRF token, user summary, and USER_LOGIN audit log."""
        response = self.client.post(
            reverse("auth-login"),
            {"username": "finance_user", "password": "FinanceStrongPassword#2026"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("token", response.data)
        self.assertEqual(response.data["user"]["username"], "finance_user")
        self.assertEqual(response.data["user"]["role"], User.Role.FINANCE)
        self.assertNotIn("password", response.data["user"])

        log = AuditLog.objects.filter(action="USER_LOGIN", user=self.finance_user).first()
        self.assertIsNotNone(log)
        self.assertEqual(log.entity_id, str(self.finance_user.id))

    def test_login_wrong_password_returns_401(self) -> None:
        """Wrong password fails with 401 Unauthorized."""
        response = self.client.post(
            reverse("auth-login"),
            {"username": "finance_user", "password": "WrongPassword!"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_login_unknown_user_returns_401(self) -> None:
        """Unknown username fails with 401 Unauthorized."""
        response = self.client.post(
            reverse("auth-login"),
            {"username": "nobody", "password": "FinanceStrongPassword#2026"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_login_inactive_user_returns_401(self) -> None:
        """Deactivated user cannot obtain an auth token."""
        self.finance_user.is_active = False
        self.finance_user.save(update_fields=["is_active"])

        response = self.client.post(
            reverse("auth-login"),
            {"username": "finance_user", "password": "FinanceStrongPassword#2026"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_login_missing_fields_returns_400(self) -> None:
        """Missing credentials returns 400 Bad Request."""
        response = self.client.post(reverse("auth-login"), {}, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_logout_revokes_token_and_logs_audit(self) -> None:
        """Logout deletes the DRF token and prevents subsequent token use."""
        token = Token.objects.create(user=self.finance_user)
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {token.key}")

        logout_response = self.client.post(reverse("auth-logout"))
        self.assertEqual(logout_response.status_code, status.HTTP_200_OK)
        self.assertFalse(Token.objects.filter(user=self.finance_user).exists())
        self.assertTrue(
            AuditLog.objects.filter(action="USER_LOGOUT", user=self.finance_user).exists()
        )

        # Reusing the revoked token must fail with 401
        me_response = self.client.get(reverse("auth-me"))
        self.assertEqual(me_response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_auth_me_requires_authentication_and_returns_profile(self) -> None:
        """/api/auth/me/ returns 401 unauthenticated/invalid token and 200 with valid token."""
        unauth_response = self.client.get(reverse("auth-me"))
        self.assertEqual(unauth_response.status_code, status.HTTP_401_UNAUTHORIZED)

        self.client.credentials(HTTP_AUTHORIZATION="Token invalidtoken1234567890")
        invalid_token_response = self.client.get(reverse("auth-me"))
        self.assertEqual(invalid_token_response.status_code, status.HTTP_401_UNAUTHORIZED)

        token = Token.objects.create(user=self.finance_user)
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {token.key}")
        auth_response = self.client.get(reverse("auth-me"))
        self.assertEqual(auth_response.status_code, status.HTTP_200_OK)
        self.assertEqual(auth_response.data["username"], "finance_user")
        self.assertEqual(auth_response.data["role"], User.Role.FINANCE)

        # Confirm /api/audit-logs/ is not exposed yet (reserved for Phase 11)
        audit_endpoint_resp = self.client.get("/api/audit-logs/")
        self.assertEqual(audit_endpoint_resp.status_code, status.HTTP_404_NOT_FOUND)


@override_settings(
    SECURE_SSL_REDIRECT=False,
    SESSION_COOKIE_SECURE=False,
    CSRF_COOKIE_SECURE=False,
)
class UserManagementAPITests(APITestCase):
    """Verify Admin user management APIs and strict role enforcement."""

    def setUp(self) -> None:
        cache.clear()
        self.admin_user = User.objects.create_superuser(
            username="admin_mgr",
            email="admin_mgr@example.com",
            password="AdminStrongPassword#2026",
        )
        self.finance_user = User.objects.create_user(
            username="finance_existing",
            email="finance_existing@example.com",
            password="FinanceStrongPassword#2026",
            first_name="Meera",
            last_name="Nair",
        )
        self.admin_token = Token.objects.create(user=self.admin_user)
        self.finance_token = Token.objects.create(user=self.finance_user)

    def tearDown(self) -> None:
        cache.clear()

    def _auth_as(self, token: Token | None) -> None:
        if token is None:
            self.client.credentials()
        else:
            self.client.credentials(HTTP_AUTHORIZATION=f"Token {token.key}")

    def test_admin_can_create_finance_user_and_user_can_login(self) -> None:
        """Admin creates a FINANCE user with hashed password and audit entry."""
        self._auth_as(self.admin_token)
        response = self.client.post(
            reverse("user-list-create"),
            {
                "username": "finance_new",
                "email": "Finance_New@Example.com",
                "password": "StrongNewPassword#2026",
                "first_name": "Ravi",
                "last_name": "Kumar",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["role"], User.Role.FINANCE)
        self.assertEqual(response.data["email"], "finance_new@example.com")

        created_user = User.objects.get(username="finance_new")
        self.assertFalse(created_user.is_staff)
        self.assertFalse(created_user.is_superuser)
        self.assertTrue(created_user.check_password("StrongNewPassword#2026"))
        self.assertTrue(
            AuditLog.objects.filter(
                action="USER_CREATED",
                entity_id=str(created_user.id),
                user=self.admin_user,
            ).exists()
        )

    def test_create_user_rejects_role_or_privilege_flags(self) -> None:
        """Privilege escalation fields like role=ADMIN are rejected with 400."""
        self._auth_as(self.admin_token)
        response = self.client.post(
            reverse("user-list-create"),
            {
                "username": "escalate_attempt",
                "email": "escalate@example.com",
                "password": "StrongNewPassword#2026",
                "role": "ADMIN",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(User.objects.filter(username="escalate_attempt").exists())

    def test_create_user_rejects_weak_password_and_duplicate_email(self) -> None:
        """Weak passwords and duplicate emails fail validation with 400."""
        self._auth_as(self.admin_token)
        weak_resp = self.client.post(
            reverse("user-list-create"),
            {
                "username": "weak_user",
                "email": "weak@example.com",
                "password": "123",
            },
            format="json",
        )
        self.assertEqual(weak_resp.status_code, status.HTTP_400_BAD_REQUEST)

        dup_resp = self.client.post(
            reverse("user-list-create"),
            {
                "username": "dup_email_user",
                "email": "FINANCE_EXISTING@EXAMPLE.COM",
                "password": "StrongNewPassword#2026",
            },
            format="json",
        )
        self.assertEqual(dup_resp.status_code, status.HTTP_400_BAD_REQUEST)

    def test_finance_user_forbidden_from_all_user_management_endpoints(self) -> None:
        """FINANCE users receive 403 Forbidden on all user management APIs."""
        self._auth_as(self.finance_token)
        pk = self.finance_user.id

        endpoints = [
            ("get", reverse("user-list-create"), None),
            (
                "post",
                reverse("user-list-create"),
                {
                    "username": "blocked_create",
                    "email": "blocked@example.com",
                    "password": "StrongNewPassword#2026",
                },
            ),
            ("get", reverse("user-detail-update", args=[pk]), None),
            ("patch", reverse("user-detail-update", args=[pk]), {"first_name": "Hack"}),
            ("post", reverse("user-activate", args=[pk]), None),
            ("post", reverse("user-deactivate", args=[pk]), None),
        ]
        for method, url, payload in endpoints:
            resp = getattr(self.client, method)(url, payload, format="json")
            self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)

    def test_unauthenticated_blocked_from_user_management_endpoints(self) -> None:
        """Unauthenticated requests receive 401 Unauthorized."""
        self._auth_as(None)
        resp = self.client.get(reverse("user-list-create"))
        self.assertEqual(resp.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_admin_can_list_filter_and_retrieve_user(self) -> None:
        """Admin can list users with role/is_active filters and view user detail."""
        self._auth_as(self.admin_token)
        list_resp = self.client.get(reverse("user-list-create"), {"role": "FINANCE", "is_active": "true"})
        self.assertEqual(list_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(list_resp.data["count"], 1)
        self.assertEqual(len(list_resp.data["results"]), 1)
        self.assertEqual(list_resp.data["results"][0]["username"], "finance_existing")

        detail_resp = self.client.get(
            reverse("user-detail-update", args=[self.finance_user.id])
        )
        self.assertEqual(detail_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(detail_resp.data["username"], "finance_existing")

        missing_resp = self.client.get(reverse("user-detail-update", args=[99999]))
        self.assertEqual(missing_resp.status_code, status.HTTP_404_NOT_FOUND)

    def test_user_list_validates_query_parameters_strictly(self) -> None:
        """GET /api/users/ rejects invalid role/is_active values and unsupported params with 400."""
        self._auth_as(self.admin_token)

        # Valid role (case-insensitive) & boolean formats (true/false/1/0)
        for valid_query in (
            {"role": "admin", "is_active": "1"},
            {"role": "FINANCE", "is_active": "true"},
            {"is_active": "0"},
            {"is_active": "false"},
            {"page": "1"},
        ):
            ok_resp = self.client.get(reverse("user-list-create"), valid_query)
            self.assertEqual(ok_resp.status_code, status.HTTP_200_OK, valid_query)

        # Invalid enum, invalid boolean, blank values, and unknown query params -> 400
        for bad_query in (
            {"role": "SUPERADMIN"},
            {"role": ""},
            {"role": "   "},
            {"is_active": "maybe"},
            {"is_active": "2"},
            {"is_active": ""},
            {"email": "finance_existing@example.com"},
            {"unknown_param": "value"},
        ):
            bad_resp = self.client.get(reverse("user-list-create"), bad_query)
            self.assertEqual(bad_resp.status_code, status.HTTP_400_BAD_REQUEST, bad_query)

    def test_duplicate_username_and_email_on_create_and_patch_and_noop_update(self) -> None:
        """Duplicate username/email fails with 400; unchanged email PATCH is a clean no-op."""
        self._auth_as(self.admin_token)

        dup_username = self.client.post(
            reverse("user-list-create"),
            {
                "username": "finance_existing",
                "email": "brand_new@example.com",
                "password": "StrongNewPassword#2026",
            },
            format="json",
        )
        self.assertEqual(dup_username.status_code, status.HTTP_400_BAD_REQUEST)

        other_user = User.objects.create_user(
            username="finance_other",
            email="finance_other@example.com",
            password="OtherPassword#2026",
        )
        dup_patch = self.client.patch(
            reverse("user-detail-update", args=[self.finance_user.id]),
            {"email": "FINANCE_OTHER@EXAMPLE.COM"},
            format="json",
        )
        self.assertEqual(dup_patch.status_code, status.HTTP_400_BAD_REQUEST)
        self.finance_user.refresh_from_db()
        self.assertEqual(self.finance_user.email, "finance_existing@example.com")

        # Same email with mixed case normalizes to same value -> no-op without spurious AuditLog
        before_count = AuditLog.objects.filter(
            action="USER_UPDATED",
            entity_id=str(other_user.id),
        ).count()
        noop_patch = self.client.patch(
            reverse("user-detail-update", args=[other_user.id]),
            {"email": "FINANCE_OTHER@EXAMPLE.COM"},
            format="json",
        )
        self.assertEqual(noop_patch.status_code, status.HTTP_200_OK)
        self.assertEqual(
            AuditLog.objects.filter(
                action="USER_UPDATED",
                entity_id=str(other_user.id),
            ).count(),
            before_count,
        )

    def test_service_layer_validates_models_and_never_masks_unexpected_integrity_errors(self) -> None:
        """Service calls enforce full_clean, roll back on AuditLog error, and propagate unexpected IntegrityErrors."""
        with self.assertRaises(DRFValidationError):
            create_finance_user(
                acting_admin=self.admin_user,
                validated_data={
                    "username": "bad username with spaces",
                    "email": "valid_user@example.com",
                    "password": "StrongNewPassword#2026",
                },
            )
        self.assertFalse(User.objects.filter(email="valid_user@example.com").exists())

        with self.assertRaises(DRFValidationError):
            update_user_profile(
                acting_admin=self.admin_user,
                target_user=self.finance_user,
                validated_data={"email": "not-an-email"},
            )

        with patch("apps.users.services.record_audit_log", side_effect=RuntimeError("audit write failed")):
            with self.assertRaisesMessage(RuntimeError, "audit write failed"):
                create_finance_user(
                    acting_admin=self.admin_user,
                    validated_data={
                        "username": "rolled_back_user",
                        "email": "rolled_back@example.com",
                        "password": "StrongNewPassword#2026",
                    },
                )
        self.assertFalse(User.objects.filter(username="rolled_back_user").exists())

        with patch(
            "apps.users.services.record_audit_log",
            side_effect=IntegrityError("unrelated integrity failure"),
        ):
            with self.assertRaisesMessage(IntegrityError, "unrelated integrity failure"):
                create_finance_user(
                    acting_admin=self.admin_user,
                    validated_data={
                        "username": "unexpected_ie_user",
                        "email": "unexpected_ie@example.com",
                        "password": "StrongNewPassword#2026",
                    },
                )
        self.assertFalse(User.objects.filter(username="unexpected_ie_user").exists())

    def test_admin_can_update_permitted_fields_and_blocks_restricted_fields(self) -> None:
        """PATCH allows profile updates with audit log and blocks role/password edits."""
        self._auth_as(self.admin_token)
        ok_resp = self.client.patch(
            reverse("user-detail-update", args=[self.finance_user.id]),
            {"first_name": "Updated", "email": "Updated.Finance@Example.com"},
            format="json",
        )
        self.assertEqual(ok_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(ok_resp.data["first_name"], "Updated")
        self.assertEqual(ok_resp.data["email"], "updated.finance@example.com")
        self.assertTrue(
            AuditLog.objects.filter(
                action="USER_UPDATED",
                entity_id=str(self.finance_user.id),
            ).exists()
        )

        bad_resp = self.client.patch(
            reverse("user-detail-update", args=[self.finance_user.id]),
            {"role": "ADMIN"},
            format="json",
        )
        self.assertEqual(bad_resp.status_code, status.HTTP_400_BAD_REQUEST)

    def test_admin_deactivate_revokes_token_and_reactivate_restores_access(self) -> None:
        """Deactivating revokes token immediately; reactivating restores login."""
        self._auth_as(self.admin_token)
        deact_resp = self.client.post(
            reverse("user-deactivate", args=[self.finance_user.id])
        )
        self.assertEqual(deact_resp.status_code, status.HTTP_200_OK)
        self.assertFalse(deact_resp.data["is_active"])
        self.assertFalse(Token.objects.filter(user=self.finance_user).exists())
        self.assertTrue(
            AuditLog.objects.filter(
                action="USER_DEACTIVATED",
                entity_id=str(self.finance_user.id),
            ).exists()
        )

        # Deactivated user's old token no longer works
        self._auth_as(self.finance_token)
        me_resp = self.client.get(reverse("auth-me"))
        self.assertEqual(me_resp.status_code, status.HTTP_401_UNAUTHORIZED)

        # Re-deactivating returns 400
        self._auth_as(self.admin_token)
        dup_deact = self.client.post(
            reverse("user-deactivate", args=[self.finance_user.id])
        )
        self.assertEqual(dup_deact.status_code, status.HTTP_400_BAD_REQUEST)

        # Reactivate
        act_resp = self.client.post(
            reverse("user-activate", args=[self.finance_user.id])
        )
        self.assertEqual(act_resp.status_code, status.HTTP_200_OK)
        self.assertTrue(act_resp.data["is_active"])
        self.assertTrue(
            AuditLog.objects.filter(
                action="USER_ACTIVATED",
                entity_id=str(self.finance_user.id),
            ).exists()
        )

        # Reactivated user can log in again
        self._auth_as(None)
        login_resp = self.client.post(
            reverse("auth-login"),
            {"username": "finance_existing", "password": "FinanceStrongPassword#2026"},
            format="json",
        )
        self.assertEqual(login_resp.status_code, status.HTTP_200_OK)

    def test_admin_cannot_deactivate_own_account(self) -> None:
        """Admin self-deactivation is rejected with 400 Bad Request."""
        self._auth_as(self.admin_token)
        resp = self.client.post(
            reverse("user-deactivate", args=[self.admin_user.id])
        )
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.admin_user.refresh_from_db()
        self.assertTrue(self.admin_user.is_active)

    def test_sensitive_secrets_not_exposed_in_logs_or_audit_records(self) -> None:
        """Passwords, tokens, and SECRET_KEY never appear in logs or AuditLog entries."""
        raw_password = "UniqueSecretPassword#9988"
        with self.assertLogs("apps.users", level="INFO") as captured:
            self.client.post(
                reverse("auth-login"),
                {"username": "finance_existing", "password": "WrongSecretValue#7766"},
                format="json",
            )
            self._auth_as(self.admin_token)
            create_resp = self.client.post(
                reverse("user-list-create"),
                {
                    "username": "secret_check_fin",
                    "email": "secret_check@example.com",
                    "password": raw_password,
                },
                format="json",
            )
            self.assertEqual(create_resp.status_code, status.HTTP_201_CREATED)
            self.assertNotIn("password", create_resp.data)

            self._auth_as(None)
            login_resp = self.client.post(
                reverse("auth-login"),
                {"username": "secret_check_fin", "password": raw_password},
                format="json",
            )
            self.assertEqual(login_resp.status_code, status.HTTP_200_OK)
            issued_token = login_resp.data["token"]

            self.client.credentials(HTTP_AUTHORIZATION=f"Token {issued_token}")
            self.client.post(reverse("auth-logout"))

        combined_logs = "\n".join(captured.output)
        for sensitive_value in (
            raw_password,
            "WrongSecretValue#7766",
            issued_token,
            self.admin_token.key,
            settings.SECRET_KEY,
        ):
            self.assertNotIn(sensitive_value, combined_logs)

        for entry in AuditLog.objects.all():
            serialized_entry = f"{entry.description} {json.dumps(entry.metadata)}"
            self.assertNotIn(raw_password, serialized_entry)
            self.assertNotIn(issued_token, serialized_entry)
            self.assertNotIn(settings.SECRET_KEY, serialized_entry)


@override_settings(
    SECURE_SSL_REDIRECT=False,
    SESSION_COOKIE_SECURE=False,
    CSRF_COOKIE_SECURE=False,
)
class LiveHTTPWorkflowTests(LiveServerTestCase):
    """Execute real TCP HTTP requests against Django's running WSGI server."""

    def setUp(self) -> None:
        cache.clear()
        self.admin_user = User.objects.create_superuser(
            username="live_admin",
            email="live_admin@example.com",
            password="LiveAdminPassword#2026",
        )

    def tearDown(self) -> None:
        cache.clear()

    def _http_request(
        self,
        method: str,
        path: str,
        payload: dict | None = None,
        token: str | None = None,
    ) -> tuple[int, dict]:
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Token {token}"
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(
            f"{self.live_server_url}{path}",
            data=body,
            headers=headers,
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_end_to_end_live_http_auth_and_user_management_workflow(self) -> None:
        """All Phase 2 routes work over real HTTP with expected status codes."""
        # 1. Health check
        code, data = self._http_request("GET", "/api/health/")
        self.assertEqual(code, 200)
        self.assertEqual(data["status"], "ok")

        # 2. Unauthenticated blocked
        code, _ = self._http_request("GET", "/api/users/")
        self.assertEqual(code, 401)

        # 3. Admin login
        code, login_data = self._http_request(
            "POST",
            "/api/auth/login/",
            {"username": "live_admin", "password": "LiveAdminPassword#2026"},
        )
        self.assertEqual(code, 200)
        admin_token = login_data["token"]
        self.assertEqual(login_data["user"]["role"], "ADMIN")

        # 4. Admin /api/auth/me/
        code, me_data = self._http_request("GET", "/api/auth/me/", token=admin_token)
        self.assertEqual(code, 200)
        self.assertEqual(me_data["username"], "live_admin")

        # 5. Admin creates FINANCE user
        code, created = self._http_request(
            "POST",
            "/api/users/",
            {
                "username": "live_finance",
                "email": "live_finance@example.com",
                "password": "LiveFinancePassword#2026",
                "first_name": "Kiran",
                "last_name": "Sen",
            },
            token=admin_token,
        )
        self.assertEqual(code, 201)
        self.assertEqual(created["role"], "FINANCE")
        fin_id = created["id"]

        # 6. List, retrieve, update via <int:pk>
        code, listed = self._http_request("GET", "/api/users/?role=FINANCE", token=admin_token)
        self.assertEqual(code, 200)
        self.assertEqual(listed["count"], 1)

        code, detail = self._http_request("GET", f"/api/users/{fin_id}/", token=admin_token)
        self.assertEqual(code, 200)
        self.assertEqual(detail["username"], "live_finance")

        code, updated = self._http_request(
            "PATCH",
            f"/api/users/{fin_id}/",
            {"first_name": "KiranUpdated"},
            token=admin_token,
        )
        self.assertEqual(code, 200)
        self.assertEqual(updated["first_name"], "KiranUpdated")

        # 7. Deactivate & activate via <int:pk>
        code, deact = self._http_request("POST", f"/api/users/{fin_id}/deactivate/", token=admin_token)
        self.assertEqual(code, 200)
        self.assertFalse(deact["is_active"])

        code, act = self._http_request("POST", f"/api/users/{fin_id}/activate/", token=admin_token)
        self.assertEqual(code, 200)
        self.assertTrue(act["is_active"])

        # 8. Finance login & 403 on user management
        code, fin_login = self._http_request(
            "POST",
            "/api/auth/login/",
            {"username": "live_finance", "password": "LiveFinancePassword#2026"},
        )
        self.assertEqual(code, 200)
        fin_token = fin_login["token"]

        code, _ = self._http_request("GET", "/api/users/", token=fin_token)
        self.assertEqual(code, 403)

        # 9. Finance logout & post-logout 401
        code, _ = self._http_request("POST", "/api/auth/logout/", token=fin_token)
        self.assertEqual(code, 200)

        code, _ = self._http_request("GET", "/api/auth/me/", token=fin_token)
        self.assertEqual(code, 401)


@override_settings(
    SECURE_SSL_REDIRECT=False,
    SESSION_COOKIE_SECURE=False,
    CSRF_COOKIE_SECURE=False,
)
class RateLimitingAPITests(APITestCase):
    """Verify login, anonymous API, and authenticated user rate limiting with HTTP 429."""

    def setUp(self) -> None:
        cache.clear()
        self.user_a = User.objects.create_user(
            username="throttle_user_a",
            email="throttle_a@example.com",
            password="ThrottlePasswordA#2026",
        )
        self.user_b = User.objects.create_user(
            username="throttle_user_b",
            email="throttle_b@example.com",
            password="ThrottlePasswordB#2026",
        )
        self.token_a = Token.objects.create(user=self.user_a)
        self.token_b = Token.objects.create(user=self.user_b)

    def tearDown(self) -> None:
        cache.clear()

    @contextmanager
    def _override_throttle_rates(self, *, anon: str, user: str, login: str):
        rates = {
            "anon": anon,
            "user": user,
            "login": login,
        }
        drf_settings = copy.deepcopy(settings.REST_FRAMEWORK)
        drf_settings["DEFAULT_THROTTLE_RATES"] = rates
        with (
            override_settings(REST_FRAMEWORK=drf_settings),
            patch.dict(SimpleRateThrottle.THROTTLE_RATES, rates, clear=False),
        ):
            yield

    def test_login_throttling_returns_429_and_retry_after(self) -> None:
        """Exceeding the login throttle scope returns HTTP 429 with Retry-After."""
        with self._override_throttle_rates(anon="20/minute", user="20/minute", login="2/minute"):
            for _ in range(2):
                resp = self.client.post(
                    reverse("auth-login"),
                    {"username": "throttle_user_a", "password": "WrongPassword!"},
                    format="json",
                )
                self.assertEqual(resp.status_code, status.HTTP_401_UNAUTHORIZED)

            throttled = self.client.post(
                reverse("auth-login"),
                {"username": "throttle_user_a", "password": "ThrottlePasswordA#2026"},
                format="json",
            )
            self.assertEqual(throttled.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
            self.assertIn("Retry-After", throttled.headers)
            self.assertGreaterEqual(int(throttled.headers["Retry-After"]), 1)
            self.assertIn("detail", throttled.data)

    def test_anonymous_api_throttling_returns_429_and_leaves_health_unthrottled(self) -> None:
        """Anonymous requests beyond anon limit return 429 on AllowAny DRF views, while /api/health/ stays open."""
        with self._override_throttle_rates(anon="2/minute", user="20/minute", login="20/minute"):
            for _ in range(2):
                resp = self.client.post(
                    reverse("auth-login"),
                    {"username": "throttle_user_a", "password": "WrongPassword!"},
                    format="json",
                )
                self.assertEqual(resp.status_code, status.HTTP_401_UNAUTHORIZED)

            throttled = self.client.post(
                reverse("auth-login"),
                {"username": "throttle_user_a", "password": "WrongPassword!"},
                format="json",
            )
            self.assertEqual(throttled.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
            self.assertIn("Retry-After", throttled.headers)
            self.assertGreaterEqual(int(throttled.headers["Retry-After"]), 1)

            health_resp = self.client.get(reverse("health-check"))
            self.assertEqual(health_resp.status_code, status.HTTP_200_OK)

    def test_authenticated_user_throttling_isolated_per_user(self) -> None:
        """Authenticated throttle limits one user without blocking other active users."""
        with self._override_throttle_rates(anon="20/minute", user="3/minute", login="10/minute"):
            self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.token_a.key}")
            for _ in range(3):
                resp = self.client.get(reverse("auth-me"))
                self.assertEqual(resp.status_code, status.HTTP_200_OK)

            throttled_a = self.client.get(reverse("auth-me"))
            self.assertEqual(throttled_a.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
            self.assertIn("Retry-After", throttled_a.headers)

            # Separate user bucket remains unaffected
            self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.token_b.key}")
            ok_b = self.client.get(reverse("auth-me"))
            self.assertEqual(ok_b.status_code, status.HTTP_200_OK)


@override_settings(
    SECURE_SSL_REDIRECT=False,
    SESSION_COOKIE_SECURE=False,
    CSRF_COOKIE_SECURE=False,
)
class UserConcurrencyIntegrityTests(TransactionTestCase):
    """Verify PostgreSQL unique-constraint race handling and row locking across threads."""

    def setUp(self) -> None:
        cache.clear()
        self.admin_user = User.objects.create_superuser(
            username="conc_admin",
            email="conc_admin@example.com",
            password="AdminStrongPassword#2026",
        )

    def tearDown(self) -> None:
        connections.close_all()
        cache.clear()

    def test_concurrent_user_creation_email_and_username_race_returns_validation_error(self) -> None:
        """Concurrent create_finance_user calls with duplicate email/username allow 1 and raise clean 400."""
        for label, payloads, expected_field in (
            (
                "email",
                [
                    {
                        "username": "race_user_1",
                        "email": "SharedRace@Example.com",
                        "password": "RacePassword#2026",
                    },
                    {
                        "username": "race_user_2",
                        "email": "sharedrace@example.com",
                        "password": "RacePassword#2026",
                    },
                ],
                "email",
            ),
            (
                "username",
                [
                    {
                        "username": "shared_race_name",
                        "email": "unique_1@example.com",
                        "password": "RacePassword#2026",
                    },
                    {
                        "username": "shared_race_name",
                        "email": "unique_2@example.com",
                        "password": "RacePassword#2026",
                    },
                ],
                "username",
            ),
        ):
            barrier = threading.Barrier(2)
            results: list[tuple[str, object]] = []
            lock = threading.Lock()

            def _worker(data: dict) -> None:
                try:
                    barrier.wait(timeout=5)
                    user = create_finance_user(
                        acting_admin=self.admin_user,
                        validated_data=data,
                    )
                    with lock:
                        results.append(("ok", user))
                except DRFValidationError as exc:
                    with lock:
                        results.append(("validation_error", exc.detail))
                except Exception as exc:  # pragma: no cover - captured for failure reporting
                    with lock:
                        results.append(("unexpected", exc))
                finally:
                    connections.close_all()

            threads = [threading.Thread(target=_worker, args=(payload,)) for payload in payloads]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=15)

            successes = [item for item in results if item[0] == "ok"]
            val_errors = [item for item in results if item[0] == "validation_error"]
            unexpected = [item for item in results if item[0] == "unexpected"]
            self.assertEqual(unexpected, [], f"Unexpected error in {label} race: {unexpected}")
            self.assertEqual(len(successes), 1, results)
            self.assertEqual(len(val_errors), 1, results)
            self.assertIn(expected_field, val_errors[0][1])

        self.assertEqual(
            User.objects.filter(email="sharedrace@example.com").count(),
            1,
        )
        self.assertEqual(
            User.objects.filter(username="shared_race_name").count(),
            1,
        )

    def test_concurrent_email_updates_handle_unique_constraint_cleanly(self) -> None:
        """Concurrent PATCH updates assigning two users the same email allow 1 and raise clean 400."""
        user_1 = User.objects.create_user(
            username="race_patch_1",
            email="race_patch_1@example.com",
            password="PatchPassword#2026",
        )
        user_2 = User.objects.create_user(
            username="race_patch_2",
            email="race_patch_2@example.com",
            password="PatchPassword#2026",
        )

        barrier = threading.Barrier(2)
        results: list[tuple[str, object]] = []
        lock = threading.Lock()

        def _worker(target: User) -> None:
            try:
                barrier.wait(timeout=5)
                updated = update_user_profile(
                    acting_admin=self.admin_user,
                    target_user=target,
                    validated_data={"email": "TARGET_SHARED@Example.com"},
                )
                with lock:
                    results.append(("ok", updated.id))
            except DRFValidationError as exc:
                with lock:
                    results.append(("validation_error", exc.detail))
            except Exception as exc:  # pragma: no cover - captured for failure reporting
                with lock:
                    results.append(("unexpected", exc))
            finally:
                connections.close_all()

        t1 = threading.Thread(target=_worker, args=(user_1,))
        t2 = threading.Thread(target=_worker, args=(user_2,))
        t1.start()
        t2.start()
        t1.join(timeout=15)
        t2.join(timeout=15)

        successes = [item for item in results if item[0] == "ok"]
        val_errors = [item for item in results if item[0] == "validation_error"]
        unexpected = [item for item in results if item[0] == "unexpected"]
        self.assertEqual(unexpected, [], f"Unexpected error: {unexpected}")
        self.assertEqual(len(successes), 1, results)
        self.assertEqual(len(val_errors), 1, results)
        self.assertIn("email", val_errors[0][1])
        self.assertEqual(User.objects.filter(email="target_shared@example.com").count(), 1)
        self.assertEqual(AuditLog.objects.filter(action="USER_UPDATED").count(), 1)

    def test_concurrent_updates_to_same_user_serialized_without_lost_changes(self) -> None:
        """Concurrent profile updates on one user serialize via FOR UPDATE without stale overwrites."""
        target = User.objects.create_user(
            username="race_same_user",
            email="race_same@example.com",
            password="SameUserPassword#2026",
            first_name="Initial",
            last_name="User",
        )
        stale_copy = User.objects.get(pk=target.pk)

        barrier = threading.Barrier(2)
        errors: list[Exception] = []
        lock = threading.Lock()

        def _worker(user_obj: User, payload: dict) -> None:
            try:
                barrier.wait(timeout=5)
                update_user_profile(
                    acting_admin=self.admin_user,
                    target_user=user_obj,
                    validated_data=payload,
                )
            except Exception as exc:  # pragma: no cover - captured for failure reporting
                with lock:
                    errors.append(exc)
            finally:
                connections.close_all()

        t1 = threading.Thread(target=_worker, args=(target, {"first_name": "UpdatedFirst"}))
        t2 = threading.Thread(target=_worker, args=(stale_copy, {"last_name": "UpdatedLast"}))
        t1.start()
        t2.start()
        t1.join(timeout=15)
        t2.join(timeout=15)

        self.assertEqual(errors, [])
        target.refresh_from_db()
        self.assertEqual(target.first_name, "UpdatedFirst")
        self.assertEqual(target.last_name, "UpdatedLast")
        self.assertEqual(
            AuditLog.objects.filter(action="USER_UPDATED", entity_id=str(target.id)).count(),
            2,
        )


@override_settings(
    SECURE_SSL_REDIRECT=False,
    SESSION_COOKIE_SECURE=False,
    CSRF_COOKIE_SECURE=False,
)
class DjangoAdminUserSecurityTests(APITestCase):
    """Verify CustomUserAdmin superuser-only restrictions and transactional AuditLog auditing."""

    def setUp(self) -> None:
        self.superuser = User.objects.create_superuser(
            username="sec_superuser",
            email="sec_super@example.com",
            password="SuperStrongPassword#2026",
        )
        self.normal_admin = User.objects.create_user(
            username="sec_normal_admin",
            email="sec_norm_admin@example.com",
            password="NormAdminPassword#2026",
            role=User.Role.ADMIN,
        )
        self.finance = User.objects.create_user(
            username="sec_finance",
            email="sec_finance@example.com",
            password="FinanceStrongPassword#2026",
        )
        self.delegated_staff = User.objects.create_user(
            username="sec_delegated_staff",
            email="sec_staff@example.com",
            password="StaffStrongPassword#2026",
            role=User.Role.ADMIN,
            is_staff=True,
            is_superuser=False,
        )
        user_perms = Permission.objects.filter(
            content_type__app_label="users",
            content_type__model="user",
        )
        self.delegated_staff.user_permissions.add(*user_perms)
        self.model_admin = CustomUserAdmin(User, AdminSite())
        self.factory = RequestFactory()

    def test_anonymous_finance_and_normal_admin_cannot_access_user_admin(self) -> None:
        """Anonymous, FINANCE, and non-staff ADMIN accounts are denied /admin/users/user/."""
        changelist_url = reverse("admin:users_user_changelist")
        add_url = reverse("admin:users_user_add")
        pw_url = reverse("admin:auth_user_password_change", args=[self.superuser.id])

        for url in (changelist_url, add_url, pw_url):
            anon_res = self.client.get(url)
            self.assertEqual(anon_res.status_code, status.HTTP_302_FOUND)
            self.assertIn("/admin/login/", anon_res["Location"])

        for non_staff_user in (self.finance, self.normal_admin):
            self.client.force_login(non_staff_user)
            for url in (changelist_url, add_url, pw_url):
                res = self.client.get(url)
                self.assertEqual(res.status_code, status.HTTP_302_FOUND)
                self.assertIn("/admin/login/", res["Location"])
            req = self.factory.get(changelist_url)
            req.user = non_staff_user
            self.assertFalse(self.model_admin.has_module_permission(req))
            self.assertFalse(self.model_admin.has_view_permission(req, self.finance))
            self.assertFalse(self.model_admin.has_add_permission(req))
            self.assertFalse(self.model_admin.has_change_permission(req, self.finance))
            self.assertFalse(self.model_admin.has_delete_permission(req, self.finance))

    def test_delegated_non_superuser_staff_with_change_user_blocked_from_privilege_and_password_ops(
        self,
    ) -> None:
        """Non-superuser staff with change_user cannot view, edit, escalate, or reset passwords."""
        self.client.force_login(self.delegated_staff)
        changelist_url = reverse("admin:users_user_changelist")
        add_url = reverse("admin:users_user_add")
        super_change_url = reverse("admin:users_user_change", args=[self.superuser.id])
        self_change_url = reverse("admin:users_user_change", args=[self.delegated_staff.id])
        super_pw_url = reverse("admin:auth_user_password_change", args=[self.superuser.id])

        for url in (changelist_url, add_url, super_change_url, self_change_url, super_pw_url):
            self.assertEqual(self.client.get(url).status_code, status.HTTP_403_FORBIDDEN)

        # Attempt escalation on self, modification of superuser, and superuser password reset
        escalate_res = self.client.post(
            self_change_url,
            {
                "username": self.delegated_staff.username,
                "email": self.delegated_staff.email,
                "role": User.Role.ADMIN,
                "is_active": "on",
                "is_staff": "on",
                "is_superuser": "on",
            },
        )
        self.assertEqual(escalate_res.status_code, status.HTTP_403_FORBIDDEN)

        super_edit_res = self.client.post(
            super_change_url,
            {
                "username": self.superuser.username,
                "email": self.superuser.email,
                "role": User.Role.FINANCE,
                "is_active": "",
                "is_staff": "",
                "is_superuser": "",
            },
        )
        self.assertEqual(super_edit_res.status_code, status.HTTP_403_FORBIDDEN)

        pw_reset_res = self.client.post(
            super_pw_url,
            {
                "usable_password": "true",
                "password1": "HijackPassword#2026",
                "password2": "HijackPassword#2026",
            },
        )
        self.assertEqual(pw_reset_res.status_code, status.HTTP_403_FORBIDDEN)

        self.delegated_staff.refresh_from_db()
        self.superuser.refresh_from_db()
        self.assertFalse(self.delegated_staff.is_superuser)
        self.assertTrue(self.superuser.is_superuser)
        self.assertTrue(self.superuser.check_password("SuperStrongPassword#2026"))

        # Defense-in-depth checks at ModelAdmin method layer
        req = self.factory.post(super_change_url)
        req.user = self.delegated_staff
        self.assertEqual(list(self.model_admin.get_queryset(req)), [])
        self.assertEqual(self.model_admin.get_actions(req), {})
        readonly = self.model_admin.get_readonly_fields(req, self.superuser)
        for field in ("is_superuser", "is_staff", "groups", "user_permissions", "role"):
            self.assertIn(field, readonly)
        with self.assertRaises(PermissionDenied):
            self.model_admin.save_model(req, self.delegated_staff, None, True)
        with self.assertRaises(PermissionDenied):
            self.model_admin.delete_model(req, self.finance)

    def test_superuser_admin_lifecycle_audited_and_failed_audit_rolls_back_state(self) -> None:
        """Superuser operations log non-secret before/after AuditLogs; audit failures roll back."""
        self.client.force_login(self.superuser)
        group = Group.objects.create(name="ops_review")
        perm = Permission.objects.get(codename="view_auditlog")

        # 1. Create user via /admin/users/user/add/
        add_res = self.client.post(
            reverse("admin:users_user_add"),
            {
                "username": "admin_created_u1",
                "email": "admin_created_u1@example.com",
                "role": User.Role.FINANCE,
                "usable_password": "true",
                "password1": "CreatedStrongPassword#2026",
                "password2": "CreatedStrongPassword#2026",
            },
        )
        self.assertEqual(add_res.status_code, status.HTTP_302_FOUND)
        created_user = User.objects.get(username="admin_created_u1")
        created_log = AuditLog.objects.get(
            action="USER_ADMIN_CREATED",
            entity_id=str(created_user.id),
        )
        self.assertEqual(created_log.user, self.superuser)
        self.assertEqual(created_log.metadata["after"]["role"], User.Role.FINANCE)
        self.assertNotIn("CreatedStrongPassword#2026", str(created_log.metadata))
        self.assertNotIn("password", created_log.metadata["after"])

        # Issue an API token to verify admin deactivation/password change revokes it
        Token.objects.create(user=created_user)
        local_joined = dj_timezone.localtime(created_user.date_joined)

        # 2. Update role, is_staff, is_superuser, and groups via /admin/users/user/<id>/change/
        change_url = reverse("admin:users_user_change", args=[created_user.id])
        change_res = self.client.post(
            change_url,
            {
                "username": created_user.username,
                "email": created_user.email,
                "first_name": "",
                "last_name": "",
                "role": User.Role.ADMIN,
                "is_active": "on",
                "is_staff": "on",
                "is_superuser": "on",
                "groups": [str(group.id)],
                "user_permissions": [str(perm.id)],
                "date_joined_0": local_joined.strftime("%Y-%m-%d"),
                "date_joined_1": local_joined.strftime("%H:%M:%S"),
            },
        )
        self.assertEqual(change_res.status_code, status.HTTP_302_FOUND)
        created_user.refresh_from_db()
        self.assertEqual(created_user.role, User.Role.ADMIN)
        self.assertTrue(created_user.is_staff)
        self.assertTrue(created_user.is_superuser)
        self.assertTrue(created_user.groups.filter(pk=group.pk).exists())

        updated_log = AuditLog.objects.get(
            action="USER_ADMIN_UPDATED",
            entity_id=str(created_user.id),
        )
        self.assertEqual(updated_log.metadata["before"]["role"], User.Role.FINANCE)
        self.assertEqual(updated_log.metadata["after"]["role"], User.Role.ADMIN)
        self.assertFalse(updated_log.metadata["before"]["is_superuser"])
        self.assertTrue(updated_log.metadata["after"]["is_superuser"])

        perm_log = AuditLog.objects.get(
            action="USER_ADMIN_PERMISSIONS_UPDATED",
            entity_id=str(created_user.id),
        )
        self.assertEqual(perm_log.metadata["before"]["groups"], [])
        self.assertEqual(perm_log.metadata["after"]["groups"], ["ops_review"])

        # 3. Password reset via /admin/users/user/<id>/password/ revokes token and omits secrets
        pw_url = reverse("admin:auth_user_password_change", args=[created_user.id])
        pw_res = self.client.post(
            pw_url,
            {
                "usable_password": "true",
                "password1": "ResetStrongPassword#2026",
                "password2": "ResetStrongPassword#2026",
            },
        )
        self.assertEqual(pw_res.status_code, status.HTTP_302_FOUND)
        created_user.refresh_from_db()
        self.assertTrue(created_user.check_password("ResetStrongPassword#2026"))
        self.assertFalse(Token.objects.filter(user=created_user).exists())
        pw_log = AuditLog.objects.get(
            action="USER_ADMIN_PASSWORD_CHANGED",
            entity_id=str(created_user.id),
        )
        self.assertNotIn("ResetStrongPassword#2026", pw_log.description)
        self.assertNotIn("ResetStrongPassword#2026", str(pw_log.metadata))
        self.assertTrue(pw_log.metadata["after"]["has_usable_password"])

        # 4. Audit failure rolls back both changeform update AND password reset atomically
        with patch("apps.users.admin.record_audit_log", side_effect=RuntimeError("audit down")):
            with self.assertRaises(RuntimeError):
                self.client.post(
                    change_url,
                    {
                        "username": created_user.username,
                        "email": created_user.email,
                        "first_name": "ShouldRollback",
                        "last_name": "",
                        "role": User.Role.FINANCE,
                        "is_active": "on",
                        "date_joined_0": local_joined.strftime("%Y-%m-%d"),
                        "date_joined_1": local_joined.strftime("%H:%M:%S"),
                    },
                )
            with self.assertRaises(RuntimeError):
                self.client.post(
                    pw_url,
                    {
                        "usable_password": "true",
                        "password1": "RolledBackPassword#2026",
                        "password2": "RolledBackPassword#2026",
                    },
                )

        created_user.refresh_from_db()
        self.assertEqual(created_user.first_name, "")
        self.assertEqual(created_user.role, User.Role.ADMIN)
        self.assertTrue(created_user.is_superuser)
        self.assertTrue(created_user.check_password("ResetStrongPassword#2026"))
        self.assertFalse(created_user.check_password("RolledBackPassword#2026"))

        # 5. Superuser delete via Django Admin creates USER_ADMIN_DELETED AuditLog
        deleted_id = created_user.id
        del_res = self.client.post(
            reverse("admin:users_user_delete", args=[deleted_id]),
            {"post": "yes"},
        )
        self.assertEqual(del_res.status_code, status.HTTP_302_FOUND)
        self.assertFalse(User.objects.filter(pk=deleted_id).exists())
        del_log = AuditLog.objects.get(action="USER_ADMIN_DELETED", entity_id=str(deleted_id))
        self.assertEqual(del_log.metadata["before"]["username"], "admin_created_u1")
        self.assertIsNone(del_log.metadata["after"])

    def test_superuser_bulk_delete_audited_and_failed_audit_rolls_back(self) -> None:
        """CustomUserAdmin.delete_queryset audits every deleted user and rolls back on audit error."""
        self.client.force_login(self.superuser)
        changelist_url = reverse("admin:users_user_changelist")

        u1 = User.objects.create_user(
            username="bulk_del_1",
            email="bulk_del_1@example.com",
            password="BulkPassword1#2026",
            role=User.Role.FINANCE,
        )
        u2 = User.objects.create_user(
            username="bulk_del_2",
            email="bulk_del_2@example.com",
            password="BulkPassword2#2026",
            role=User.Role.ADMIN,
        )
        u1_id, u2_id = u1.id, u2.id

        res = self.client.post(
            changelist_url,
            {
                "action": "delete_selected",
                "_selected_action": [str(u1_id), str(u2_id)],
                "post": "yes",
            },
        )
        self.assertEqual(res.status_code, status.HTTP_302_FOUND)
        self.assertFalse(User.objects.filter(pk__in=[u1_id, u2_id]).exists())

        for uid, uname, expected_role in (
            (u1_id, "bulk_del_1", User.Role.FINANCE),
            (u2_id, "bulk_del_2", User.Role.ADMIN),
        ):
            log = AuditLog.objects.get(action="USER_ADMIN_DELETED", entity_id=str(uid))
            self.assertEqual(log.user, self.superuser)
            self.assertEqual(log.metadata["before"]["username"], uname)
            self.assertEqual(log.metadata["before"]["role"], expected_role)
            self.assertIsNone(log.metadata["after"])
            self.assertNotIn("password", log.metadata["before"])
            self.assertNotIn("BulkPassword", str(log.metadata))
            self.assertNotIn("BulkPassword", log.description)

        # Simulated audit failure mid-bulk-delete rolls back entire bulk deletion atomically
        rb1 = User.objects.create_user(
            username="bulk_rb_1",
            email="bulk_rb_1@example.com",
            password="BulkRollback1#2026",
        )
        rb2 = User.objects.create_user(
            username="bulk_rb_2",
            email="bulk_rb_2@example.com",
            password="BulkRollback2#2026",
        )
        ok_log = AuditLog(action="TEMP")
        with patch(
            "apps.users.admin.record_audit_log",
            side_effect=[ok_log, RuntimeError("bulk audit failure")],
        ):
            with self.assertRaises(RuntimeError):
                self.client.post(
                    changelist_url,
                    {
                        "action": "delete_selected",
                        "_selected_action": [str(rb1.id), str(rb2.id)],
                        "post": "yes",
                    },
                )

        self.assertEqual(User.objects.filter(pk__in=[rb1.id, rb2.id]).count(), 2)
        self.assertEqual(
            AuditLog.objects.filter(
                action="USER_ADMIN_DELETED",
                entity_id__in=[str(rb1.id), str(rb2.id)],
            ).count(),
            0,
        )


@override_settings(
    SECURE_SSL_REDIRECT=False,
    SESSION_COOKIE_SECURE=False,
    CSRF_COOKIE_SECURE=False,
)
class BoundedJSONParserUsersTests(APITestCase):
    """Verify BoundedJSONParser enforces the 1 MB limit across standard JSON endpoints."""

    def setUp(self) -> None:
        self.admin = User.objects.create_superuser(
            username="json_bound_admin",
            email="json_bound_admin@example.com",
            password="AdminStrongPassword#2026",
        )
        self.admin_token = Token.objects.create(user=self.admin)

    def test_standard_json_endpoints_enforce_1mb_limit_with_token_auth_and_chunked_streams(
        self,
    ) -> None:
        """JSON <= 1 MB succeeds under TokenAuth; > 1 MB fails cleanly with HTTP 400."""
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.admin_token.key}")
        users_url = reverse("user-list-create")

        # Valid JSON just below 1 MB succeeds (padded with valid JSON whitespace)
        base_payload = (
            '{"username": "under_1mb_fin", '
            '"email": "under_1mb_fin@example.com", '
            '"password": "StrongFinancePassword#2026"}'
        )
        pad_len = (900 * 1024) - len(base_payload)
        under_limit_body = base_payload[:-1] + (" " * pad_len) + "}"
        res_ok = self.client.post(users_url, data=under_limit_body, content_type="application/json")
        self.assertEqual(res_ok.status_code, status.HTTP_201_CREATED, res_ok.data)

        # Over 1 MB JSON payload using TokenAuthentication returns controlled 400 without bypassing
        oversized_pad = "a" * ((1024 * 1024) + 100)
        over_limit_body = (
            '{"username": "over_1mb_fin", '
            '"email": "over_1mb_fin@example.com", '
            '"password": "StrongFinancePassword#2026", '
            f'"first_name": "{oversized_pad}"'
            "}"
        )
        res_big = self.client.post(users_url, data=over_limit_body, content_type="application/json")
        self.assertEqual(res_big.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("1 MB", str(res_big.data))
        self.assertFalse(User.objects.filter(username="over_1mb_fin").exists())

        # Verify bounded chunked stream reading works even when Content-Length is absent
        parser = BoundedJSONParser()
        over_bytes = over_limit_body.encode("utf-8")
        stream = io.BytesIO(over_bytes)
        req = RequestFactory().post(users_url, data=b"", content_type="application/json")
        req.META.pop("CONTENT_LENGTH", None)
        with self.assertRaises(ParseError):
            parser.parse(stream, parser_context={"request": req})
        # Last chunk reads at most remaining + 1 bytes (= MAX_JSON_BODY_SIZE_BYTES + 1 total)
        self.assertLessEqual(stream.tell(), settings.MAX_JSON_BODY_SIZE_BYTES + 1)

        # Stream without size-accepting read(size) is rejected safely with ParseError
        class _UnboundedStream:
            called = False

            def read(self) -> bytes:
                self.called = True
                return b"{}"

        unbounded_stream = _UnboundedStream()
        with self.assertRaises(ParseError):
            parser.parse(unbounded_stream, parser_context={"request": req})
        self.assertFalse(unbounded_stream.called)
        # Normal login route also blocks > 1 MB JSON
        login_res = self.client.post(
            reverse("auth-login"),
            data=over_limit_body,
            content_type="application/json",
        )
        self.assertEqual(login_res.status_code, status.HTTP_400_BAD_REQUEST)
