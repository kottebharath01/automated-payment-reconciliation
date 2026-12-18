"""Automated tests for custom User model, AuditLog, authentication, and permissions."""

from contextlib import contextmanager
import copy
import io
import json
import threading
import time
import urllib.error
import urllib.request
from unittest.mock import patch

from django.conf import settings
from django.contrib.admin.sites import AdminSite
from django.contrib.auth.models import AnonymousUser, Group, Permission
from django.core.cache import cache
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, OperationalError, connection, connections, transaction
from django.test import (
    LiveServerTestCase,
    RequestFactory,
    TestCase,
    TransactionTestCase,
    override_settings,
)
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone as dj_timezone
from rest_framework import status
from rest_framework.authtoken.models import Token
from rest_framework.exceptions import (
    ParseError,
    PermissionDenied as DRFPermissionDenied,
    ValidationError as DRFValidationError,
)
from rest_framework.test import APITestCase
from rest_framework.throttling import SimpleRateThrottle

from apps.payments.parsers import BoundedJSONParser
from apps.users.admin import AuditLogAdmin, CustomUserAdmin
from apps.users.audit_services import (
    DEFAULT_AUDIT_LOG_BULK_SIZE,
    record_audit_log,
    record_audit_logs_bulk,
)
from apps.users.models import AuditLog, User
from apps.users.permissions import (
    IsAdminOrFinanceRole,
    IsAdminRole,
    extract_valid_actor_pk,
    require_active_user_actor,
    validate_actor_record,
)
from apps.users.services import (
    create_finance_user,
    set_user_active_status,
    update_user_profile,
)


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

    def test_login_rejects_unsupported_fields_without_authenticating(self) -> None:
        """Extra fields on POST /api/auth/login/ return 400 without issuing token or login audit."""
        audit_before = AuditLog.objects.filter(action="USER_LOGIN").count()
        response = self.client.post(
            reverse("auth-login"),
            {
                "username": "finance_user",
                "password": "FinanceStrongPassword#2026",
                "extra_flag": True,
                "device_id": "abc",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("non_field_errors", response.data)
        self.assertIn("device_id, extra_flag", str(response.data["non_field_errors"]))
        self.assertFalse(Token.objects.filter(user=self.finance_user).exists())
        self.finance_user.refresh_from_db()
        self.assertIsNone(self.finance_user.last_login)
        self.assertEqual(AuditLog.objects.filter(action="USER_LOGIN").count(), audit_before)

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
        self.assertIn("password", weak_resp.data)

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

    def test_create_user_enforces_password_attribute_similarity_and_preserves_restricted_field_checks(
        self,
    ) -> None:
        """Passwords similar to username, email, first_name, or last_name fail with 400 under password."""
        self._auth_as(self.admin_token)
        users_url = reverse("user-list-create")
        user_count_before = User.objects.count()

        similar_cases = [
            (
                "username",
                {
                    "username": "karthik_verma",
                    "email": "other.person@example.com",
                    "first_name": "Arjun",
                    "last_name": "Rao",
                    "password": "karthik_verma99",
                },
            ),
            (
                "email",
                {
                    "username": "ops_alpha_1",
                    "email": "deepaksharma@finrecon.org",
                    "first_name": "Arjun",
                    "last_name": "Rao",
                    "password": "DeepakSharma#1",
                },
            ),
            (
                "first_name",
                {
                    "username": "ops_beta_2",
                    "email": "beta.ops@example.com",
                    "first_name": "Chandrasekhar",
                    "last_name": "Nair",
                    "password": "Chandrasekhar#1",
                },
            ),
            (
                "last_name",
                {
                    "username": "ops_gamma_3",
                    "email": "gamma.ops@example.com",
                    "first_name": "Rohan",
                    "last_name": "Subramanian",
                    "password": "Subramanian#1",
                },
            ),
        ]

        for attr_name, payload in similar_cases:
            resp = self.client.post(users_url, payload, format="json")
            self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST, attr_name)
            self.assertIn("password", resp.data, attr_name)
            self.assertFalse(
                User.objects.filter(username=payload["username"]).exists(),
                attr_name,
            )

        self.assertEqual(User.objects.count(), user_count_before)

        # Restricted-field protection remains effective even when password is weak or similar
        for bad_pw in ("123", "escalate_sim99"):
            restricted_resp = self.client.post(
                users_url,
                {
                    "username": "escalate_sim",
                    "email": "escalate_sim@example.com",
                    "password": bad_pw,
                    "role": "ADMIN",
                },
                format="json",
            )
            self.assertEqual(restricted_resp.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertFalse(User.objects.filter(username="escalate_sim").exists())

        # Strong password unrelated to user attributes succeeds with 201 Created
        ok_resp = self.client.post(
            users_url,
            {
                "username": "ops_delta_4",
                "email": "delta.ops@example.com",
                "first_name": "Rohan",
                "last_name": "Nair",
                "password": "V9$kLm!qZr8#Tx2",
            },
            format="json",
        )
        self.assertEqual(ok_resp.status_code, status.HTTP_201_CREATED, ok_resp.data)
        created_user = User.objects.get(username="ops_delta_4")
        self.assertTrue(created_user.check_password("V9$kLm!qZr8#Tx2"))

    def test_create_user_username_normalization_whitespace_nfkc_length_and_case(self) -> None:
        """Create API trims outer whitespace, applies NFKC, enforces max length, and preserves case."""
        self._auth_as(self.admin_token)
        users_url = reverse("user-list-create")

        # A. Outer whitespace is trimmed and stored cleanly
        trimmed_resp = self.client.post(
            users_url,
            {
                "username": "  trimmed_fin  ",
                "email": "trimmed.fin@example.com",
                "password": "V9$kLm!qZr8#Tx2",
            },
            format="json",
        )
        self.assertEqual(trimmed_resp.status_code, status.HTTP_201_CREATED, trimmed_resp.data)
        self.assertEqual(trimmed_resp.data["username"], "trimmed_fin")
        self.assertTrue(User.objects.filter(username="trimmed_fin").exists())

        # B. Whitespace-only username is rejected with 400 and creates no user
        count_before_blank = User.objects.count()
        for blank_username in ("   ", " \t\n "):
            blank_resp = self.client.post(
                users_url,
                {
                    "username": blank_username,
                    "email": "blank.user@example.com",
                    "password": "V9$kLm!qZr8#Tx2",
                },
                format="json",
            )
            self.assertEqual(blank_resp.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertIn("username", blank_resp.data)
        self.assertEqual(User.objects.count(), count_before_blank)
        self.assertFalse(User.objects.filter(email="blank.user@example.com").exists())

        # C. Unicode compatibility characters normalize via NFKC ("ａｌｉｃｅ" -> "alice")
        nfkc_resp = self.client.post(
            users_url,
            {
                "username": "\uff41\uff4c\uff49\uff43\uff45",
                "email": "alice.nfkc@example.com",
                "password": "V9$kLm!qZr8#Tx2",
            },
            format="json",
        )
        self.assertEqual(nfkc_resp.status_code, status.HTTP_201_CREATED, nfkc_resp.data)
        self.assertEqual(nfkc_resp.data["username"], "alice")
        self.assertTrue(User.objects.filter(username="alice").exists())
        self.assertFalse(User.objects.filter(username="\uff41\uff4c\uff49\uff43\uff45").exists())

        # D. NFKC-equivalent duplicate ("ａｌｉｃｅ" when "alice" exists) fails with 400 under username
        count_before_dup = User.objects.count()
        dup_nfkc_resp = self.client.post(
            users_url,
            {
                "username": "\uff41\uff4c\uff49\uff43\uff45",
                "email": "alice.dup@example.com",
                "password": "V9$kLm!qZr8#Tx2",
            },
            format="json",
        )
        self.assertEqual(dup_nfkc_resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("username", dup_nfkc_resp.data)
        self.assertEqual(User.objects.filter(username="alice").count(), 1)
        self.assertEqual(User.objects.count(), count_before_dup)
        self.assertFalse(User.objects.filter(email="alice.dup@example.com").exists())

        # E. Case is preserved (no lowercasing)
        case_resp = self.client.post(
            users_url,
            {
                "username": "Finance_Operator",
                "email": "finance.operator@example.com",
                "password": "V9$kLm!qZr8#Tx2",
            },
            format="json",
        )
        self.assertEqual(case_resp.status_code, status.HTTP_201_CREATED, case_resp.data)
        self.assertEqual(case_resp.data["username"], "Finance_Operator")
        self.assertTrue(User.objects.filter(username="Finance_Operator").exists())

        # F. Post-NFKC length > 150 fails under username even if raw length <= 150 (76 * "ﬁ" -> 152 chars)
        count_before_long = User.objects.count()
        over_limit_raw = "\ufb01" * 76
        self.assertLessEqual(len(over_limit_raw), 150)
        long_resp = self.client.post(
            users_url,
            {
                "username": over_limit_raw,
                "email": "too.long.nfkc@example.com",
                "password": "V9$kLm!qZr8#Tx2",
            },
            format="json",
        )
        self.assertEqual(long_resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("username", long_resp.data)
        self.assertEqual(User.objects.count(), count_before_long)
        self.assertFalse(User.objects.filter(email="too.long.nfkc@example.com").exists())

    def test_create_user_password_similarity_uses_normalized_username(self) -> None:
        """Fix 4 password similarity checks compare against the NFKC-normalized username."""
        self._auth_as(self.admin_token)
        users_url = reverse("user-list-create")
        count_before = User.objects.count()

        similarity_cases = [
            {
                "username": "\ufb01nance_ops",
                "email": "ligature.ops@example.com",
                "password": "finance_ops#2026",
            },
            {
                "username": "\uff41\uff4c\uff49\uff43\uff45_\uff4f\uff50\uff53",
                "email": "fullwidth.ops@example.com",
                "password": "alice_ops#2026",
            },
        ]
        for payload in similarity_cases:
            resp = self.client.post(users_url, payload, format="json")
            self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST, payload["username"])
            self.assertIn("password", resp.data, payload["username"])
            self.assertFalse(User.objects.filter(email=payload["email"]).exists())

        self.assertEqual(User.objects.count(), count_before)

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

    def test_create_user_rejects_unknown_and_readonly_fields(self) -> None:
        """POST /api/users/ rejects unknown and read-only fields with 400 and preserves minimal valid creation."""
        self._auth_as(self.admin_token)
        users_url = reverse("user-list-create")
        user_count_before = User.objects.count()
        audit_count_before = AuditLog.objects.filter(action="USER_CREATED").count()

        base_payload = {
            "username": "unknown_field_target",
            "email": "unknown_field_target@example.com",
            "password": "StrongUnrelatedPassword#2026",
        }
        rejected_cases = [
            ({"firstName": "Ravi"}, "firstName"),
            ({"unknown_flag": True}, "unknown_flag"),
            ({"id": 999}, "id"),
            ({"date_joined": "2026-01-01T00:00:00Z"}, "date_joined"),
            (
                {"firstName": "Ravi", "unknown_flag": True, "id": 999},
                "firstName, id, unknown_flag",
            ),
        ]
        for extra_fields, expected_fragment in rejected_cases:
            resp = self.client.post(users_url, {**base_payload, **extra_fields}, format="json")
            self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST, extra_fields)
            self.assertIn("non_field_errors", resp.data, extra_fields)
            self.assertIn(expected_fragment, str(resp.data["non_field_errors"]), extra_fields)

        self.assertFalse(User.objects.filter(username="unknown_field_target").exists())
        self.assertEqual(User.objects.count(), user_count_before)
        self.assertEqual(AuditLog.objects.filter(action="USER_CREATED").count(), audit_count_before)

        # Omitting optional first_name and last_name remains valid (201 Created)
        minimal_resp = self.client.post(users_url, base_payload, format="json")
        self.assertEqual(minimal_resp.status_code, status.HTTP_201_CREATED, minimal_resp.data)
        self.assertEqual(minimal_resp.data["first_name"], "")
        self.assertEqual(minimal_resp.data["last_name"], "")

    def test_update_user_rejects_unknown_readonly_and_disallowed_fields(self) -> None:
        """PATCH /api/users/<pk>/ rejects unknown, read-only, and disallowed fields and preserves valid/empty PATCH."""
        self._auth_as(self.admin_token)
        detail_url = reverse("user-detail-update", args=[self.finance_user.id])
        orig_email = self.finance_user.email
        orig_first = self.finance_user.first_name
        orig_last = self.finance_user.last_name
        orig_role = self.finance_user.role
        orig_active = self.finance_user.is_active
        audit_before = AuditLog.objects.filter(
            action="USER_UPDATED",
            entity_id=str(self.finance_user.id),
        ).count()

        unknown_payloads = [
            ({"firstName": "Typo"}, "firstName"),
            ({"first_name": "ValidButWithExtra", "unknown_flag": True}, "unknown_flag"),
            ({"id": 9999}, "id"),
            ({"date_joined": "2026-01-01T00:00:00Z"}, "date_joined"),
            (
                {"id": 9999, "date_joined": "2026-01-01T00:00:00Z"},
                "date_joined, id",
            ),
        ]
        for payload, expected_fragment in unknown_payloads:
            resp = self.client.patch(detail_url, payload, format="json")
            self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST, payload)
            self.assertIn("non_field_errors", resp.data, payload)
            self.assertIn(expected_fragment, str(resp.data["non_field_errors"]), payload)

        disallowed_payloads = [
            {"role": "ADMIN"},
            {"is_staff": True},
            {"is_superuser": True},
            {"is_active": False},
            {"username": "changed_username"},
            {"password": "NewStrongPassword#2026"},
        ]
        for payload in disallowed_payloads:
            resp = self.client.patch(detail_url, payload, format="json")
            self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST, payload)
            self.assertIn("non_field_errors", resp.data, payload)

        self.finance_user.refresh_from_db()
        self.assertEqual(self.finance_user.email, orig_email)
        self.assertEqual(self.finance_user.first_name, orig_first)
        self.assertEqual(self.finance_user.last_name, orig_last)
        self.assertEqual(self.finance_user.role, orig_role)
        self.assertEqual(self.finance_user.is_active, orig_active)
        self.assertEqual(
            AuditLog.objects.filter(
                action="USER_UPDATED",
                entity_id=str(self.finance_user.id),
            ).count(),
            audit_before,
        )

        # Empty PATCH remains a clean 200 no-op without spurious AuditLog
        empty_resp = self.client.patch(detail_url, {}, format="json")
        self.assertEqual(empty_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(
            AuditLog.objects.filter(
                action="USER_UPDATED",
                entity_id=str(self.finance_user.id),
            ).count(),
            audit_before,
        )

        # Valid single-field PATCH still succeeds with 200 OK
        single_resp = self.client.patch(detail_url, {"last_name": "Patel"}, format="json")
        self.assertEqual(single_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(single_resp.data["last_name"], "Patel")
        self.assertEqual(
            AuditLog.objects.filter(
                action="USER_UPDATED",
                entity_id=str(self.finance_user.id),
            ).count(),
            audit_before + 1,
        )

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

    def test_non_superuser_admin_cannot_modify_or_toggle_superuser_accounts(self) -> None:
        """Non-superuser ADMIN receives 403 on PATCH/activate/deactivate targeting a superuser."""
        non_super_admin = User.objects.create_user(
            username="non_super_admin",
            email="non_super_admin@example.com",
            password="NonSuperAdminPassword#2026",
            role=User.Role.ADMIN,
            is_staff=False,
            is_superuser=False,
        )
        non_super_token = Token.objects.create(user=non_super_admin)

        inactive_superuser = User.objects.create_superuser(
            username="inactive_superuser",
            email="inactive_super@example.com",
            password="InactiveSuperPassword#2026",
            first_name="Locked",
            last_name="Super",
            is_active=False,
        )

        self._auth_as(non_super_token)
        audit_count_before = AuditLog.objects.count()
        orig_email = self.admin_user.email
        orig_first = self.admin_user.first_name

        # 1. Cannot PATCH active superuser profile (even with invalid/valid body -> 403)
        patch_resp = self.client.patch(
            reverse("user-detail-update", args=[self.admin_user.id]),
            {"first_name": "Hijacked", "email": "hijacked@example.com"},
            format="json",
        )
        self.assertEqual(patch_resp.status_code, status.HTTP_403_FORBIDDEN)

        invalid_patch_resp = self.client.patch(
            reverse("user-detail-update", args=[self.admin_user.id]),
            {"email": "not-an-email"},
            format="json",
        )
        self.assertEqual(invalid_patch_resp.status_code, status.HTTP_403_FORBIDDEN)

        # 2. Cannot deactivate active superuser (and token stays intact)
        deact_resp = self.client.post(
            reverse("user-deactivate", args=[self.admin_user.id])
        )
        self.assertEqual(deact_resp.status_code, status.HTTP_403_FORBIDDEN)
        self.assertTrue(Token.objects.filter(user=self.admin_user).exists())

        # 3. Cannot activate inactive or active superuser (403 takes precedence over 400)
        act_inactive_resp = self.client.post(
            reverse("user-activate", args=[inactive_superuser.id])
        )
        self.assertEqual(act_inactive_resp.status_code, status.HTTP_403_FORBIDDEN)

        act_active_resp = self.client.post(
            reverse("user-activate", args=[self.admin_user.id])
        )
        self.assertEqual(act_active_resp.status_code, status.HTTP_403_FORBIDDEN)

        # 4. Superusers' state and audit logs remain completely unchanged
        self.admin_user.refresh_from_db()
        inactive_superuser.refresh_from_db()
        self.assertEqual(self.admin_user.email, orig_email)
        self.assertEqual(self.admin_user.first_name, orig_first)
        self.assertTrue(self.admin_user.is_active)
        self.assertFalse(inactive_superuser.is_active)
        self.assertEqual(AuditLog.objects.count(), audit_count_before)

        # 5. Service-layer calls directly enforce the same rule
        with self.assertRaises(DRFPermissionDenied):
            update_user_profile(
                acting_admin=non_super_admin,
                target_user=self.admin_user,
                validated_data={"first_name": "ServiceBypass"},
            )
        with self.assertRaises(DRFPermissionDenied):
            set_user_active_status(
                acting_admin=non_super_admin,
                target_user=self.admin_user,
                is_active=False,
            )
        with self.assertRaises(DRFPermissionDenied):
            set_user_active_status(
                acting_admin=non_super_admin,
                target_user=inactive_superuser,
                is_active=True,
            )
        self.assertEqual(AuditLog.objects.count(), audit_count_before)

        # 6. Peer non-superuser ADMIN management remains unchanged by this task
        peer_admin = User.objects.create_user(
            username="peer_non_super_admin",
            email="peer_admin@example.com",
            password="PeerAdminPassword#2026",
            role=User.Role.ADMIN,
            is_staff=False,
            is_superuser=False,
        )
        peer_patch = self.client.patch(
            reverse("user-detail-update", args=[peer_admin.id]),
            {"first_name": "PeerUpdated"},
            format="json",
        )
        self.assertEqual(peer_patch.status_code, status.HTTP_200_OK)
        peer_deact = self.client.post(reverse("user-deactivate", args=[peer_admin.id]))
        self.assertEqual(peer_deact.status_code, status.HTTP_200_OK)
        peer_act = self.client.post(reverse("user-activate", args=[peer_admin.id]))
        self.assertEqual(peer_act.status_code, status.HTTP_200_OK)

    def test_superuser_can_update_and_toggle_other_superuser_accounts(self) -> None:
        """Legitimate active superusers retain full PATCH/activate/deactivate access."""
        other_superuser = User.objects.create_superuser(
            username="other_superuser",
            email="other_super@example.com",
            password="OtherSuperPassword#2026",
        )
        other_token = Token.objects.create(user=other_superuser)

        self._auth_as(self.admin_token)
        patch_resp = self.client.patch(
            reverse("user-detail-update", args=[other_superuser.id]),
            {"first_name": "SuperUpdated", "email": "Other_Super_New@Example.com"},
            format="json",
        )
        self.assertEqual(patch_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(patch_resp.data["first_name"], "SuperUpdated")
        self.assertEqual(patch_resp.data["email"], "other_super_new@example.com")

        deact_resp = self.client.post(
            reverse("user-deactivate", args=[other_superuser.id])
        )
        self.assertEqual(deact_resp.status_code, status.HTTP_200_OK)
        self.assertFalse(deact_resp.data["is_active"])
        self.assertFalse(Token.objects.filter(pk=other_token.pk).exists())

        act_resp = self.client.post(
            reverse("user-activate", args=[other_superuser.id])
        )
        self.assertEqual(act_resp.status_code, status.HTTP_200_OK)
        self.assertTrue(act_resp.data["is_active"])
        self.assertTrue(
            AuditLog.objects.filter(
                action="USER_UPDATED",
                entity_id=str(other_superuser.id),
                user=self.admin_user,
            ).exists()
        )
        self.assertTrue(
            AuditLog.objects.filter(
                action="USER_DEACTIVATED",
                entity_id=str(other_superuser.id),
                user=self.admin_user,
            ).exists()
        )
        self.assertTrue(
            AuditLog.objects.filter(
                action="USER_ACTIVATED",
                entity_id=str(other_superuser.id),
                user=self.admin_user,
            ).exists()
        )

    def test_service_functions_require_active_authenticated_admin_actor(self) -> None:
        """create_finance_user, update_user_profile, and set_user_active_status reject non-ADMIN/inactive/unauthenticated actors."""
        inactive_admin = User.objects.create_user(
            username="svc_inactive_admin",
            email="svc_inactive_admin@example.com",
            password="InactiveAdminPassword#2026",
            role=User.Role.ADMIN,
            is_active=False,
        )
        non_admin_role_actor = User(
            username="svc_viewer",
            email="svc_viewer@example.com",
            role="VIEWER",
            is_active=True,
        )
        unauthenticated_admin = type(
            "_UnauthAdmin",
            (),
            {"is_authenticated": False, "is_active": True, "role": User.Role.ADMIN},
        )()

        disallowed_actors = (
            None,
            AnonymousUser(),
            unauthenticated_admin,
            self.finance_user,
            inactive_admin,
            non_admin_role_actor,
        )

        user_count_before = User.objects.count()
        audit_count_before = AuditLog.objects.count()
        token_count_before = Token.objects.count()
        orig_first_name = self.finance_user.first_name
        orig_email = self.finance_user.email
        orig_active = self.finance_user.is_active

        for actor in disallowed_actors:
            with self.assertRaises(DRFPermissionDenied):
                create_finance_user(
                    acting_admin=actor,
                    validated_data={
                        "username": "blocked_svc_fin",
                        "email": "blocked_svc_fin@example.com",
                        "password": "StrongSvcPassword#2026",
                    },
                )

            with self.assertRaises(DRFPermissionDenied):
                update_user_profile(
                    acting_admin=actor,
                    target_user=self.finance_user,
                    validated_data={"first_name": "UnauthorizedEdit"},
                )

            with self.assertRaises(DRFPermissionDenied):
                set_user_active_status(
                    acting_admin=actor,
                    target_user=self.finance_user,
                    is_active=False,
                )

            with self.assertRaises(DRFPermissionDenied):
                set_user_active_status(
                    acting_admin=actor,
                    target_user=inactive_admin,
                    is_active=True,
                )

        self.finance_user.refresh_from_db()
        inactive_admin.refresh_from_db()
        self.assertEqual(User.objects.count(), user_count_before)
        self.assertEqual(AuditLog.objects.count(), audit_count_before)
        self.assertEqual(Token.objects.count(), token_count_before)
        self.assertTrue(Token.objects.filter(pk=self.finance_token.pk).exists())
        self.assertEqual(self.finance_user.first_name, orig_first_name)
        self.assertEqual(self.finance_user.email, orig_email)
        self.assertEqual(self.finance_user.is_active, orig_active)
        self.assertFalse(inactive_admin.is_active)

        # Active authenticated non-superuser ADMIN remains permitted for FINANCE targets
        active_admin = User.objects.create_user(
            username="svc_active_admin",
            email="svc_active_admin@example.com",
            password="ActiveAdminPassword#2026",
            role=User.Role.ADMIN,
            is_active=True,
        )
        created = create_finance_user(
            acting_admin=active_admin,
            validated_data={
                "username": "allowed_svc_fin",
                "email": "allowed_svc_fin@example.com",
                "password": "StrongSvcPassword#2026",
            },
        )
        self.assertEqual(created.role, User.Role.FINANCE)
        updated = update_user_profile(
            acting_admin=active_admin,
            target_user=created,
            validated_data={"first_name": "AllowedEdit"},
        )
        self.assertEqual(updated.first_name, "AllowedEdit")
        created_token = Token.objects.create(user=created)
        deactivated = set_user_active_status(
            acting_admin=active_admin,
            target_user=created,
            is_active=False,
        )
        self.assertFalse(deactivated.is_active)
        self.assertFalse(Token.objects.filter(pk=created_token.pk).exists())
        reactivated = set_user_active_status(
            acting_admin=active_admin,
            target_user=deactivated,
            is_active=True,
        )
        self.assertTrue(reactivated.is_active)

    def test_set_user_active_status_rolls_back_on_audit_failure(self) -> None:
        """AuditLog write failure during deactivation rolls back status and token deletion."""
        audit_count_before = AuditLog.objects.count()

        with patch(
            "apps.users.services.record_audit_log",
            side_effect=RuntimeError("audit write failed"),
        ):
            with self.assertRaisesMessage(RuntimeError, "audit write failed"):
                set_user_active_status(
                    acting_admin=self.admin_user,
                    target_user=self.finance_user,
                    is_active=False,
                )

        self.finance_user.refresh_from_db()
        self.assertTrue(self.finance_user.is_active)
        self.assertTrue(Token.objects.filter(pk=self.finance_token.pk).exists())
        self.assertEqual(AuditLog.objects.count(), audit_count_before)

    def test_service_functions_reject_stale_inactive_demoted_deleted_and_unsaved_admin_actors(
        self,
    ) -> None:
        """Service authorization re-queries DB state and rejects stale, deleted, or unsaved ADMIN actors."""
        inactive_target = User.objects.create_user(
            username="stale_test_inactive_target",
            email="stale_inactive_target@example.com",
            password="InactiveTargetPassword#2026",
            is_active=False,
        )

        # 1. Stale inactive ADMIN (DB deactivated without refreshing Python instance)
        deactivated_admin = User.objects.create_user(
            username="stale_deact_admin",
            email="stale_deact_admin@example.com",
            password="StaleDeactPassword#2026",
            role=User.Role.ADMIN,
            is_active=True,
        )
        stale_inactive_actor = User.objects.get(pk=deactivated_admin.pk)
        self.assertTrue(stale_inactive_actor.is_authenticated)
        self.assertTrue(stale_inactive_actor.is_active)
        self.assertEqual(stale_inactive_actor.role, User.Role.ADMIN)
        User.objects.filter(pk=stale_inactive_actor.pk).update(is_active=False)

        # 2. Stale demoted ADMIN (DB role changed to FINANCE without refreshing Python instance)
        demoted_admin = User.objects.create_user(
            username="stale_demoted_admin",
            email="stale_demoted_admin@example.com",
            password="StaleDemotedPassword#2026",
            role=User.Role.ADMIN,
            is_active=True,
        )
        stale_demoted_actor = User.objects.get(pk=demoted_admin.pk)
        User.objects.filter(pk=stale_demoted_actor.pk).update(role=User.Role.FINANCE)

        # 3. Deleted actor (DB row deleted while Python object still claims active ADMIN)
        ephemeral_admin = User.objects.create_user(
            username="stale_deleted_admin",
            email="stale_deleted_admin@example.com",
            password="StaleDeletedPassword#2026",
            role=User.Role.ADMIN,
            is_active=True,
        )
        stale_deleted_actor = User.objects.get(pk=ephemeral_admin.pk)
        User.objects.filter(pk=stale_deleted_actor.pk).delete()

        # 4. Unsaved User with ADMIN attributes and invalid spoofed non-User object
        unsaved_admin = User(
            username="unsaved_admin",
            email="unsaved_admin@example.com",
            role=User.Role.ADMIN,
            is_active=True,
        )
        spoofed_actor = type(
            "_SpoofedActor",
            (),
            {
                "pk": self.admin_user.pk,
                "id": self.admin_user.id,
                "is_authenticated": True,
                "is_active": True,
                "role": User.Role.ADMIN,
                "is_superuser": True,
            },
        )()

        user_count_before = User.objects.count()
        audit_count_before = AuditLog.objects.count()
        token_count_before = Token.objects.count()
        orig_first = self.finance_user.first_name
        orig_email = self.finance_user.email
        orig_active = self.finance_user.is_active

        stale_actors = (
            ("stale_inactive", stale_inactive_actor),
            ("stale_demoted", stale_demoted_actor),
            ("stale_deleted", stale_deleted_actor),
            ("unsaved_admin", unsaved_admin),
            ("spoofed_non_user", spoofed_actor),
        )
        for label, actor in stale_actors:
            with self.assertRaises(DRFPermissionDenied, msg=f"{label}: create_finance_user"):
                create_finance_user(
                    acting_admin=actor,
                    validated_data={
                        "username": f"blocked_{label}",
                        "email": f"blocked_{label}@example.com",
                        "password": "V9$kLm!qZr8#Tx2",
                    },
                )
            with self.assertRaises(DRFPermissionDenied, msg=f"{label}: update_user_profile"):
                update_user_profile(
                    acting_admin=actor,
                    target_user=self.finance_user,
                    validated_data={"first_name": "StaleHijack"},
                )
            with self.assertRaises(DRFPermissionDenied, msg=f"{label}: deactivate"):
                set_user_active_status(
                    acting_admin=actor,
                    target_user=self.finance_user,
                    is_active=False,
                )
            with self.assertRaises(DRFPermissionDenied, msg=f"{label}: activate"):
                set_user_active_status(
                    acting_admin=actor,
                    target_user=inactive_target,
                    is_active=True,
                )

        # 5. Stale superuser flag stripped in DB cannot mutate a superuser target;
        #    DB-fresh username is used for AuditLog attribution when acting on a FINANCE user.
        stripped_super = User.objects.create_superuser(
            username="stale_super_old",
            email="stale_super@example.com",
            password="StaleSuperPassword#2026",
        )
        user_count_with_stripped = User.objects.count()
        stale_super_actor = User.objects.get(pk=stripped_super.pk)
        User.objects.filter(pk=stale_super_actor.pk).update(
            is_superuser=False,
            username="stale_super_renamed",
        )
        with self.assertRaises(DRFPermissionDenied):
            update_user_profile(
                acting_admin=stale_super_actor,
                target_user=self.admin_user,
                validated_data={"first_name": "ShouldFail"},
            )
        with self.assertRaises(DRFPermissionDenied):
            set_user_active_status(
                acting_admin=stale_super_actor,
                target_user=self.admin_user,
                is_active=False,
            )

        self.finance_user.refresh_from_db()
        inactive_target.refresh_from_db()
        self.admin_user.refresh_from_db()
        self.assertEqual(User.objects.count(), user_count_with_stripped)
        self.assertEqual(AuditLog.objects.count(), audit_count_before)
        self.assertEqual(Token.objects.count(), token_count_before)
        self.assertTrue(Token.objects.filter(pk=self.finance_token.pk).exists())
        self.assertTrue(Token.objects.filter(pk=self.admin_token.pk).exists())
        self.assertEqual(self.finance_user.first_name, orig_first)
        self.assertEqual(self.finance_user.email, orig_email)
        self.assertEqual(self.finance_user.is_active, orig_active)
        self.assertFalse(inactive_target.is_active)
        self.assertTrue(self.admin_user.is_active)

        # Active DB-verified ADMIN with stale Python username records fresh DB username in AuditLog
        updated_fin = update_user_profile(
            acting_admin=stale_super_actor,
            target_user=self.finance_user,
            validated_data={"first_name": "FreshAttribution"},
        )
        self.assertEqual(updated_fin.first_name, "FreshAttribution")
        audit_entry = AuditLog.objects.filter(
            action="USER_UPDATED",
            entity_id=str(self.finance_user.id),
        ).latest("id")
        self.assertEqual(audit_entry.user_id, stale_super_actor.pk)
        self.assertIn("stale_super_renamed", audit_entry.description)
        self.assertNotIn("stale_super_old", audit_entry.description)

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

    def test_concurrent_deactivation_allows_one_and_rejects_stale_second_attempt(self) -> None:
        """Concurrent deactivation requests prove PostgreSQL FOR UPDATE lock wait and serialize cleanly."""
        target = User.objects.create_user(
            username="race_deactivate_user",
            email="race_deactivate@example.com",
            password="DeactivateRacePassword#2026",
            is_active=True,
        )
        stale_copy = User.objects.get(pk=target.pk)
        Token.objects.create(user=target)

        worker1_holds_lock = threading.Event()
        release_worker1 = threading.Event()
        worker2_started = threading.Event()
        worker2_finished = threading.Event()

        worker1_ident_box: list[int | None] = [None]
        backend_pids: dict[str, int] = {}
        results: list[tuple[str, str, object]] = []
        lock = threading.Lock()

        def _coordinated_audit_log(*args, **kwargs):
            if threading.get_ident() == worker1_ident_box[0]:
                with connections["default"].cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid()")
                    backend_pids["worker1"] = int(cursor.fetchone()[0])
                worker1_holds_lock.set()
                release_worker1.wait(timeout=10)
            return record_audit_log(*args, **kwargs)

        def _worker1() -> None:
            try:
                worker1_ident_box[0] = threading.get_ident()
                updated = set_user_active_status(
                    acting_admin=self.admin_user,
                    target_user=target,
                    is_active=False,
                )
                with lock:
                    results.append(("worker1", "ok", updated.is_active))
            except DRFValidationError as exc:  # pragma: no cover - captured for failure reporting
                with lock:
                    results.append(("worker1", "validation_error", exc.detail))
            except Exception as exc:  # pragma: no cover - captured for failure reporting
                with lock:
                    results.append(("worker1", "unexpected", exc))
            finally:
                worker1_holds_lock.set()
                connections.close_all()

        def _worker2() -> None:
            try:
                with connections["default"].cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid()")
                    backend_pids["worker2"] = int(cursor.fetchone()[0])
                worker2_started.set()
                updated = set_user_active_status(
                    acting_admin=self.admin_user,
                    target_user=stale_copy,
                    is_active=False,
                )
                with lock:
                    results.append(("worker2", "ok", updated.is_active))
            except DRFValidationError as exc:
                with lock:
                    results.append(("worker2", "validation_error", exc.detail))
            except Exception as exc:  # pragma: no cover - captured for failure reporting
                with lock:
                    results.append(("worker2", "unexpected", exc))
            finally:
                worker2_started.set()
                worker2_finished.set()
                connections.close_all()

        t1 = threading.Thread(target=_worker1)
        t2 = threading.Thread(target=_worker2)
        observed_lock_wait = None

        with patch("apps.users.services.record_audit_log", side_effect=_coordinated_audit_log):
            t1.start()
            try:
                self.assertTrue(
                    worker1_holds_lock.wait(timeout=10),
                    "Worker 1 did not reach the row-locked critical section in time.",
                )
                self.assertIn("worker1", backend_pids)

                t2.start()
                self.assertTrue(
                    worker2_started.wait(timeout=10),
                    "Worker 2 did not start its deactivation attempt in time.",
                )
                self.assertIn("worker2", backend_pids)
                self.assertNotEqual(backend_pids["worker1"], backend_pids["worker2"])

                # Query PostgreSQL pg_stat_activity from a 3rd independent connection to
                # prove Worker 2 is actively waiting on Worker 1's row/transaction lock.
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    with connections["default"].cursor() as cursor:
                        cursor.execute(
                            """
                            SELECT pid, wait_event_type, wait_event, state, query
                            FROM pg_stat_activity
                            WHERE datname = current_database()
                              AND pid = %s
                              AND state = 'active'
                              AND wait_event_type = 'Lock'
                              AND %s = ANY(pg_blocking_pids(pid))
                            """,
                            [backend_pids["worker2"], backend_pids["worker1"]],
                        )
                        row = cursor.fetchone()
                    if row is not None:
                        observed_lock_wait = row
                        break
                    time.sleep(0.01)

                self.assertIsNotNone(
                    observed_lock_wait,
                    "Expected PostgreSQL pg_stat_activity to show Worker 2 blocked by Worker 1's lock.",
                )
                self.assertEqual(observed_lock_wait[0], backend_pids["worker2"])
                self.assertEqual(observed_lock_wait[1], "Lock")
                self.assertIn(observed_lock_wait[2], ("transactionid", "tuple"))
                self.assertEqual(observed_lock_wait[3], "active")
                self.assertIn("FOR UPDATE", observed_lock_wait[4].upper())
                self.assertFalse(worker2_finished.is_set())
            finally:
                release_worker1.set()
                if t1.is_alive():
                    t1.join(timeout=15)
                if t2.is_alive():
                    t2.join(timeout=15)
                connections.close_all()

        self.assertFalse(t1.is_alive(), "Worker 1 thread failed to terminate cleanly.")
        self.assertFalse(t2.is_alive(), "Worker 2 thread failed to terminate cleanly.")

        successes = [item for item in results if item[1] == "ok"]
        val_errors = [item for item in results if item[1] == "validation_error"]
        unexpected = [item for item in results if item[1] == "unexpected"]
        self.assertEqual(unexpected, [], f"Unexpected error: {unexpected}")
        self.assertEqual(len(successes), 1, results)
        self.assertEqual(successes[0][0], "worker1")
        self.assertFalse(successes[0][2])
        self.assertEqual(len(val_errors), 1, results)
        self.assertEqual(val_errors[0][0], "worker2")
        self.assertIn("already inactive", str(val_errors[0][2]))

        target.refresh_from_db()
        self.assertFalse(target.is_active)
        self.assertFalse(Token.objects.filter(user=target).exists())
        self.assertEqual(
            AuditLog.objects.filter(
                action="USER_DEACTIVATED",
                entity_id=str(target.id),
            ).count(),
            1,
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


class SharedActorValidationHelperTests(TestCase):
    """Verify shared DB-backed actor validation helpers and preserved paired PK locking."""

    def setUp(self) -> None:
        self.admin = User.objects.create_user(
            username="shared_helper_admin",
            email="shared_helper_admin@example.com",
            password="AdminStrongPassword#2026",
            role=User.Role.ADMIN,
        )
        self.finance = User.objects.create_user(
            username="shared_helper_finance",
            email="shared_helper_finance@example.com",
            password="FinanceStrongPassword#2026",
            role=User.Role.FINANCE,
        )

    def test_extract_valid_actor_pk_rejects_invalid_and_spoofed_actors(self) -> None:
        """None, AnonymousUser, unauthenticated, non-User objects, and unsaved Users are rejected."""
        from types import SimpleNamespace

        unsaved = User(
            username="unsaved_helper_admin",
            email="unsaved_helper_admin@example.com",
            role=User.Role.ADMIN,
            is_active=True,
        )
        spoofed = SimpleNamespace(
            pk=self.admin.pk,
            id=self.admin.id,
            is_authenticated=True,
            is_active=True,
            role=User.Role.ADMIN,
            username="spoofed",
        )

        for bad_actor in (None, AnonymousUser(), unsaved, spoofed):
            with self.assertRaises(DRFPermissionDenied):
                extract_valid_actor_pk(bad_actor, message=IsAdminRole.message)

        self.assertEqual(
            extract_valid_actor_pk(self.admin, message=IsAdminRole.message),
            self.admin.pk,
        )

    def test_require_active_user_actor_validates_current_db_state_roles_and_lock(self) -> None:
        """Helper checks live DB row, supports custom role tuples, and applies FOR UPDATE when requested."""
        # Role tuple enforcement and fresh DB copy return
        with self.assertRaises(DRFPermissionDenied):
            require_active_user_actor(
                self.finance,
                allowed_roles=(User.Role.ADMIN,),
                message=IsAdminRole.message,
            )

        self.assertEqual(
            require_active_user_actor(
                self.finance,
                allowed_roles=(User.Role.ADMIN, User.Role.FINANCE),
                message=IsAdminOrFinanceRole.message,
            ).pk,
            self.finance.pk,
        )

        # Stale in-memory copy sees updated DB username/role
        stale_admin = User.objects.get(pk=self.admin.pk)
        User.objects.filter(pk=self.admin.pk).update(username="shared_helper_admin_renamed")
        with transaction.atomic():
            with self.assertNumQueries(1) as ctx:
                locked_actor = require_active_user_actor(
                    stale_admin,
                    allowed_roles=(User.Role.ADMIN,),
                    message=IsAdminRole.message,
                    lock=True,
                )
            self.assertIn("FOR UPDATE", ctx[0]["sql"])
            self.assertEqual(locked_actor.username, "shared_helper_admin_renamed")

        # Stale copy rejected when deactivated, demoted, or deleted in DB
        User.objects.filter(pk=self.admin.pk).update(is_active=False)
        with self.assertRaises(DRFPermissionDenied):
            require_active_user_actor(
                stale_admin,
                allowed_roles=(User.Role.ADMIN,),
                message=IsAdminRole.message,
            )

        User.objects.filter(pk=self.admin.pk).update(is_active=True, role=User.Role.FINANCE)
        with self.assertRaises(DRFPermissionDenied):
            require_active_user_actor(
                stale_admin,
                allowed_roles=(User.Role.ADMIN,),
                message=IsAdminRole.message,
            )

        deletable = User.objects.create_user(
            username="deletable_shared_admin",
            email="deletable_shared_admin@example.com",
            password="AdminStrongPassword#2026",
            role=User.Role.ADMIN,
        )
        stale_deleted = User.objects.get(pk=deletable.pk)
        deletable.delete()
        with self.assertRaises(DRFPermissionDenied):
            require_active_user_actor(
                stale_deleted,
                allowed_roles=(User.Role.ADMIN,),
                message=IsAdminRole.message,
            )
        with self.assertRaises(DRFPermissionDenied):
            validate_actor_record(
                None,
                allowed_roles=(User.Role.ADMIN,),
                message=IsAdminRole.message,
            )

    def test_update_user_profile_preserves_paired_ascending_pk_lock_order(self) -> None:
        """Paired lock in _lock_admin_actor_and_target executes one FOR UPDATE query ordered by PK."""
        target_first = User.objects.create_user(
            username="paired_target_first",
            email="paired_target_first@example.com",
            password="FinanceStrongPassword#2026",
            role=User.Role.FINANCE,
        )
        acting_higher_admin = User.objects.create_user(
            username="paired_higher_admin",
            email="paired_higher_admin@example.com",
            password="AdminStrongPassword#2026",
            role=User.Role.ADMIN,
        )
        self.assertLess(target_first.pk, acting_higher_admin.pk)

        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        with CaptureQueriesContext(connection) as captured:
            update_user_profile(
                acting_admin=acting_higher_admin,
                target_user=target_first,
                validated_data={"first_name": "Updated"},
            )

        for_update_queries = [q["sql"] for q in captured if "FOR UPDATE" in q["sql"]]
        self.assertEqual(len(for_update_queries), 1)
        self.assertIn('ORDER BY "users"."id" ASC FOR UPDATE', for_update_queries[0])


class AuditLogBulkServiceTests(TestCase):
    """Verify PERF-03 record_audit_logs_bulk parity, sanitization, validation, and rollback."""

    def setUp(self) -> None:
        self.finance = User.objects.create_user(
            username="audit_bulk_fin",
            email="audit_bulk_fin@example.com",
            password="StrongPassword#2026",
            role=User.Role.FINANCE,
        )
        self.admin = User.objects.create_superuser(
            username="audit_bulk_admin",
            email="audit_bulk_admin@example.com",
            password="StrongPassword#2026",
        )

    def test_record_audit_logs_bulk_inserts_multiple_records_with_generated_ids(self) -> None:
        """Basic bulk insertion persists multiple rows in one INSERT and populates DB IDs."""
        entries = (
            entry
            for entry in [
                {
                    "user": self.finance,
                    "action": "BUSINESS_TRANSACTION_CREATED",
                    "entity_type": "BUSINESS_TRANSACTION",
                    "entity_id": 101,
                    "description": "Created txn 101.",
                    "metadata": {"order_id": "ORD-101", "amount": "10.00"},
                },
                {
                    "user": self.admin,
                    "action": "GATEWAY_TRANSACTION_CREATED",
                    "entity_type": "GATEWAY_TRANSACTION",
                    "entity_id": "202",
                    "description": "Created txn 202.",
                    "metadata": {"order_id": "ORD-202", "amount": "20.00"},
                },
                {
                    "user": None,
                    "action": "SYSTEM_NOTE",
                    "entity_type": "IMPORT_BATCH",
                },
            ]
        )

        with self.assertNumQueries(1):
            created = record_audit_logs_bulk(entries)

        self.assertEqual(len(created), 3)
        self.assertEqual(DEFAULT_AUDIT_LOG_BULK_SIZE, 1000)
        for obj in created:
            self.assertIsNotNone(obj.id)
            self.assertIsNotNone(obj.created_at)

        db_rows = list(AuditLog.objects.filter(id__in=[c.id for c in created]).order_by("id"))
        self.assertEqual(len(db_rows), 3)
        self.assertEqual(db_rows[0].user_id, self.finance.id)
        self.assertEqual(db_rows[0].entity_id, "101")
        self.assertEqual(db_rows[1].user_id, self.admin.id)
        self.assertEqual(db_rows[1].metadata, {"order_id": "ORD-202", "amount": "20.00"})
        self.assertIsNone(db_rows[2].user_id)
        self.assertEqual(db_rows[2].entity_id, "")
        self.assertEqual(db_rows[2].description, "")
        self.assertEqual(db_rows[2].metadata, {})

    def test_record_audit_logs_bulk_matches_single_record_field_and_redaction_parity(self) -> None:
        """Bulk helper matches record_audit_log() across field normalization and nested redaction."""
        payloads = [
            {
                "user": self.finance,
                "action": "SENSITIVE_PARITY_1",
                "entity_type": "USER",
                "entity_id": 55,
                "description": "Nested secret check.",
                "metadata": {
                    "password": "secret-password",
                    "new_password": "new-secret",
                    "token": "tok-123",
                    "API_KEY": "key-abc",
                    "nested": {
                        "secret_key": "sk-xyz",
                        "safe": "visible",
                        "items": [{"Authorization": "Bearer secret", "keep": 1}],
                    },
                },
            },
            {
                "user": None,
                "action": "SENSITIVE_PARITY_2",
                "entity_type": "IMPORT_BATCH",
                "entity_id": None,
                "description": "",
                "metadata": None,
            },
        ]

        single_logs = [record_audit_log(**payload) for payload in payloads]
        bulk_logs = record_audit_logs_bulk(payloads)

        self.assertEqual(len(bulk_logs), len(single_logs))
        for single, bulk in zip(single_logs, bulk_logs):
            single.refresh_from_db()
            bulk.refresh_from_db()
            self.assertEqual(bulk.user_id, single.user_id)
            self.assertEqual(bulk.action, single.action)
            self.assertEqual(bulk.entity_type, single.entity_type)
            self.assertEqual(bulk.entity_id, single.entity_id)
            self.assertEqual(bulk.description, single.description)
            self.assertEqual(bulk.metadata, single.metadata)

        self.assertEqual(bulk_logs[0].metadata["password"], "[REDACTED]")
        self.assertEqual(bulk_logs[0].metadata["new_password"], "[REDACTED]")
        self.assertEqual(bulk_logs[0].metadata["token"], "[REDACTED]")
        self.assertEqual(bulk_logs[0].metadata["API_KEY"], "[REDACTED]")
        self.assertEqual(bulk_logs[0].metadata["nested"]["secret_key"], "[REDACTED]")
        self.assertEqual(bulk_logs[0].metadata["nested"]["safe"], "visible")
        self.assertEqual(
            bulk_logs[0].metadata["nested"]["items"][0],
            {"Authorization": "[REDACTED]", "keep": 1},
        )
        self.assertEqual(bulk_logs[1].entity_id, "")
        self.assertEqual(bulk_logs[1].metadata, {})

    def test_record_audit_logs_bulk_empty_input_performs_zero_queries(self) -> None:
        """Empty iterables return [] cleanly without executing SQL INSERTs."""
        for empty_entries in ([], (), (item for item in ())):
            with self.assertNumQueries(0):
                result = record_audit_logs_bulk(empty_entries)
            self.assertEqual(result, [])
        self.assertEqual(AuditLog.objects.count(), 0)

    def test_record_audit_logs_bulk_respects_valid_and_rejects_invalid_batch_sizes(self) -> None:
        """Valid batch_size chunks INSERTs cleanly; invalid batch_size raises ValueError with 0 queries."""
        entries = [
            {
                "user": self.finance,
                "action": "CHUNK_CHECK",
                "entity_type": "BUSINESS_TRANSACTION",
                "entity_id": str(idx),
                "description": f"Row {idx}",
            }
            for idx in range(5)
        ]

        with self.assertNumQueries(3):
            created = record_audit_logs_bulk(entries, batch_size=2)
        self.assertEqual(len(created), 5)
        self.assertEqual(AuditLog.objects.filter(action="CHUNK_CHECK").count(), 5)

        for invalid_size in (0, -1, -100, True, False, None, "2", 2.5):
            with self.subTest(batch_size=invalid_size):
                with self.assertNumQueries(0):
                    with self.assertRaises(ValueError):
                        record_audit_logs_bulk([], batch_size=invalid_size)
                with self.assertNumQueries(0):
                    with self.assertRaises(ValueError):
                        record_audit_logs_bulk(entries[:1], batch_size=invalid_size)

    def test_record_audit_logs_bulk_rejects_invalid_entries_without_partial_writes(self) -> None:
        """Malformed, incomplete, or unexpected-field entries fail fast before any SQL insert."""
        unsaved_user = User(username="unsaved", email="unsaved@example.com")
        valid_entry = {
            "user": self.finance,
            "action": "VALID_FIRST",
            "entity_type": "USER",
            "entity_id": "1",
        }
        invalid_entries = [
            "not-a-mapping",
            {},
            {"user": self.finance, "action": "ONLY_ACTION"},
            {"user": self.finance, "action": "A", "entity_type": "USER", "extra": "bad"},
            {"user": unsaved_user, "action": "A", "entity_type": "USER"},
            {"user": self.finance, "action": "   ", "entity_type": "USER"},
            {"user": self.finance, "action": "A" * 101, "entity_type": "USER"},
            {"user": self.finance, "action": "A", "entity_type": "E" * 51},
            {"user": self.finance, "action": "A", "entity_type": "USER", "entity_id": True},
            {"user": self.finance, "action": "A", "entity_type": "USER", "entity_id": "X" * 65},
            {"user": self.finance, "action": "A", "entity_type": "USER", "description": None},
            {"user": self.finance, "action": "A", "entity_type": "USER", "metadata": ["not", "dict"]},
        ]

        for bad_entry in invalid_entries:
            with self.subTest(bad_entry=bad_entry):
                with self.assertNumQueries(0):
                    with self.assertRaises(ValueError):
                        record_audit_logs_bulk([valid_entry, bad_entry])

        for bad_container in (None, "str", b"bytes", valid_entry):
            with self.subTest(bad_container=type(bad_container).__name__):
                with self.assertNumQueries(0):
                    with self.assertRaises(ValueError):
                        record_audit_logs_bulk(bad_container)  # type: ignore[arg-type]

        self.assertEqual(AuditLog.objects.count(), 0)

    def test_record_audit_logs_bulk_handles_non_string_keys_and_unsaved_users_with_pk(self) -> None:
        """Mixed/non-string keys and unsaved Users (with or without PK) raise ValueError safely."""
        unsaved_no_pk = User(username="unsaved_no_pk", email="unsaved_no_pk@example.com")
        unsaved_with_pk = User(
            id=999999,
            username="unsaved_with_pk",
            email="unsaved_with_pk@example.com",
        )

        invalid_key_and_user_entries = [
            {1: "bad"},
            {(1, 2): "bad", 99: "other"},
            {
                1: "mixed",
                "extra": "unexpected",
                "user": self.finance,
                "action": "A",
                "entity_type": "USER",
            },
            {
                "user": unsaved_no_pk,
                "action": "A",
                "entity_type": "USER",
            },
            {
                "user": unsaved_with_pk,
                "action": "A",
                "entity_type": "USER",
            },
            {
                "user": AnonymousUser(),
                "action": "A",
                "entity_type": "USER",
            },
            {
                "user": "not-a-user",
                "action": "A",
                "entity_type": "USER",
            },
        ]

        for bad_entry in invalid_key_and_user_entries:
            with self.subTest(bad_entry=bad_entry):
                with self.assertNumQueries(0):
                    with self.assertRaises(ValueError):
                        record_audit_logs_bulk([bad_entry])

        self.assertEqual(AuditLog.objects.count(), 0)

        # Confirm genuinely persisted User and user=None still succeed.
        persisted = User.objects.get(pk=self.finance.pk)
        created = record_audit_logs_bulk(
            [
                {"user": persisted, "action": "PERSISTED_USER_OK", "entity_type": "USER"},
                {"user": None, "action": "NONE_USER_OK", "entity_type": "USER"},
            ]
        )
        self.assertEqual(len(created), 2)
        self.assertEqual(created[0].user_id, persisted.id)
        self.assertIsNone(created[1].user_id)

    def test_record_audit_logs_bulk_propagates_db_failures_and_preserves_caller_transaction(self) -> None:
        """DB failures propagate unchanged and caller atomic blocks roll back cleanly."""
        entries = [
            {
                "user": self.finance,
                "action": "ATOMIC_BULK_1",
                "entity_type": "BUSINESS_TRANSACTION",
                "entity_id": "1",
                "description": "Entry 1",
            },
            {
                "user": self.finance,
                "action": "ATOMIC_BULK_2",
                "entity_type": "BUSINESS_TRANSACTION",
                "entity_id": "2",
                "description": "Entry 2",
            },
        ]

        with patch(
            "apps.users.audit_services.AuditLog.objects.bulk_create",
            side_effect=OperationalError("simulated bulk audit DB failure"),
        ):
            with self.assertRaises(OperationalError):
                with transaction.atomic():
                    record_audit_log(
                        user=self.finance,
                        action="PRIOR_IN_TX",
                        entity_type="USER",
                        entity_id=self.finance.id,
                    )
                    record_audit_logs_bulk(entries)

        self.assertEqual(AuditLog.objects.count(), 0)

        # Also prove record_audit_logs_bulk does not commit independently when a caller fails afterward.
        with self.assertRaises(RuntimeError):
            with transaction.atomic():
                record_audit_logs_bulk(entries)
                raise RuntimeError("caller failed after bulk audit")

        self.assertEqual(AuditLog.objects.count(), 0)
