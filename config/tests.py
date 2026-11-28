"""Phase 1 configuration and baseline project verification tests."""

import os
from unittest.mock import patch

from django.conf import settings
from django.test import SimpleTestCase
from django.urls import reverse

from config.settings import _get_bool_env


class ProjectConfigurationTests(SimpleTestCase):
    """Verify baseline Django, DRF, database, and domain settings."""

    def test_installed_apps_include_all_modular_monolith_apps(self) -> None:
        """All six domain apps and DRF dependencies must be registered."""
        expected_apps = [
            "rest_framework",
            "rest_framework.authtoken",
            "apps.users.apps.UsersConfig",
            "apps.imports.apps.ImportsConfig",
            "apps.payments.apps.PaymentsConfig",
            "apps.reconciliation.apps.ReconciliationConfig",
            "apps.exceptions.apps.ExceptionsConfig",
            "apps.reports.apps.ReportsConfig",
        ]
        for app_path in expected_apps:
            self.assertIn(app_path, settings.INSTALLED_APPS)

    def test_database_engine_is_postgresql(self) -> None:
        """Database backend must use PostgreSQL with BIGINT auto fields."""
        db_config = settings.DATABASES["default"]
        self.assertEqual(db_config["ENGINE"], "django.db.backends.postgresql")
        self.assertEqual(settings.DEFAULT_AUTO_FIELD, "django.db.models.BigAutoField")
        self.assertEqual(settings.AUTH_USER_MODEL, "users.User")

    def test_timezone_is_enabled(self) -> None:
        """Timezone-aware datetimes must be enforced globally."""
        self.assertTrue(settings.USE_TZ)
        self.assertEqual(settings.TIME_ZONE, "Asia/Kolkata")

    def test_domain_constants_match_v1_requirements(self) -> None:
        """Allowed currencies and CSV size/error caps match V1 rules."""
        self.assertEqual(settings.ALLOWED_CURRENCIES, ("INR", "USD"))
        self.assertEqual(settings.MAX_CSV_UPLOAD_SIZE_BYTES, 10 * 1024 * 1024)
        self.assertEqual(settings.MAX_IMPORT_ERROR_DETAILS, 20)

    def test_drf_default_security_settings(self) -> None:
        """DRF must enforce authentication by default with Token and Session auth."""
        self.assertEqual(
            settings.REST_FRAMEWORK["DEFAULT_PERMISSION_CLASSES"],
            ["rest_framework.permissions.IsAuthenticated"],
        )
        self.assertEqual(
            settings.REST_FRAMEWORK["DEFAULT_AUTHENTICATION_CLASSES"],
            [
                "rest_framework.authentication.TokenAuthentication",
                "rest_framework.authentication.SessionAuthentication",
            ],
        )

    def test_get_bool_env_parses_valid_and_invalid_values(self) -> None:
        """Boolean env parser handles truthy, falsy, whitespace, and missing values."""
        with patch.dict(os.environ, {"TEST_FLAG": " True "}, clear=False):
            self.assertTrue(_get_bool_env("TEST_FLAG", default=False))
        with patch.dict(os.environ, {"TEST_FLAG": "1"}, clear=False):
            self.assertTrue(_get_bool_env("TEST_FLAG", default=False))
        with patch.dict(os.environ, {"TEST_FLAG": "false"}, clear=False):
            self.assertFalse(_get_bool_env("TEST_FLAG", default=True))
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MISSING_TEST_FLAG", None)
            self.assertTrue(_get_bool_env("MISSING_TEST_FLAG", default=True))

    def test_health_check_endpoint_returns_ok(self) -> None:
        """GET health check endpoint responds with HTTP 200 and expected JSON payload."""
        response = self.client.get(reverse("health-check"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                "status": "ok",
                "service": "payment_reconciliation",
                "version": "v1",
            },
        )

    def test_health_check_rejects_post_method(self) -> None:
        """POST to health check endpoint must return 405 Method Not Allowed."""
        response = self.client.post(reverse("health-check"))
        self.assertEqual(response.status_code, 405)
