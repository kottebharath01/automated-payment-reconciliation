"""Automated tests for custom User model, AuditLog, authentication, and permissions."""

from contextlib import contextmanager
import copy
import json
import urllib.error
import urllib.request
from unittest.mock import patch

from django.conf import settings
from django.contrib.admin.sites import AdminSite
from django.contrib.auth.models import Permission
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import LiveServerTestCase, RequestFactory, TestCase, override_settings
from django.urls import reverse
from rest_framework import status
from rest_framework.authtoken.models import Token
from rest_framework.test import APITestCase
from rest_framework.throttling import SimpleRateThrottle

from apps.users.admin import AuditLogAdmin
from apps.users.audit_services import record_audit_log
from apps.users.models import AuditLog, User
from apps.users.permissions import IsAdminOrFinanceRole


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
