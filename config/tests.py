"""Phase 1 and Phase 9.1 configuration and security verification tests."""

import json
import os
import subprocess
import sys
from unittest.mock import patch

from django.conf import settings
from django.core.cache import cache
from django.test import SimpleTestCase, override_settings
from django.urls import reverse

from config.settings import _get_bool_env, _get_int_env, _get_proxy_ssl_header, _get_throttle_rate_env


def _inspect_settings_in_subprocess(env_overrides: dict[str, str | None]) -> dict:
    """Import config.settings in a clean Python subprocess and inspect settings and deploy checks."""
    script = (
        "import io, json, sys; "
        "from django.core.management import call_command; "
        "from django.core.checks.registry import registry; "
        "from django.core.checks import Tags; "
        "import django; "
        "from django.conf import settings; "
        "django.setup(); "
        "deploy_warnings = [c.id for c in registry.run_checks(tags=[Tags.security], include_deployment_checks=True)]; "
        "payload = {"
        "'DEBUG': settings.DEBUG, "
        "'SECURE_SSL_REDIRECT': settings.SECURE_SSL_REDIRECT, "
        "'SESSION_COOKIE_SECURE': settings.SESSION_COOKIE_SECURE, "
        "'CSRF_COOKIE_SECURE': settings.CSRF_COOKIE_SECURE, "
        "'SECURE_HSTS_SECONDS': settings.SECURE_HSTS_SECONDS, "
        "'SECURE_HSTS_INCLUDE_SUBDOMAINS': settings.SECURE_HSTS_INCLUDE_SUBDOMAINS, "
        "'SECURE_HSTS_PRELOAD': settings.SECURE_HSTS_PRELOAD, "
        "'SECURE_PROXY_SSL_HEADER': settings.SECURE_PROXY_SSL_HEADER, "
        "'SECURE_CONTENT_TYPE_NOSNIFF': getattr(settings, 'SECURE_CONTENT_TYPE_NOSNIFF', None), "
        "'SESSION_COOKIE_HTTPONLY': getattr(settings, 'SESSION_COOKIE_HTTPONLY', None), "
        "'CSRF_COOKIE_HTTPONLY': getattr(settings, 'CSRF_COOKIE_HTTPONLY', None), "
        "'X_FRAME_OPTIONS': getattr(settings, 'X_FRAME_OPTIONS', None), "
        "'HAS_DEFAULT_RENDERER_CLASSES': 'DEFAULT_RENDERER_CLASSES' in settings.REST_FRAMEWORK, "
        "'DEFAULT_RENDERER_CLASSES': settings.REST_FRAMEWORK.get('DEFAULT_RENDERER_CLASSES'), "
        "'NUM_PROXIES': settings.REST_FRAMEWORK.get('NUM_PROXIES'), "
        "'deploy_warnings': sorted(deploy_warnings)"
        "}; "
        "print(json.dumps(payload))"
    )
    env = os.environ.copy()
    env["DJANGO_SETTINGS_MODULE"] = "config.settings"
    for key in (
        "DJANGO_DEBUG",
        "DJANGO_SECRET_KEY",
        "DJANGO_SECURE_SSL_REDIRECT",
        "DJANGO_SESSION_COOKIE_SECURE",
        "DJANGO_CSRF_COOKIE_SECURE",
        "DJANGO_SECURE_HSTS_SECONDS",
        "DJANGO_SECURE_HSTS_INCLUDE_SUBDOMAINS",
        "DJANGO_SECURE_HSTS_PRELOAD",
        "DJANGO_SECURE_PROXY_SSL_HEADER",
        "DJANGO_DRF_NUM_PROXIES",
        "DRF_THROTTLE_RATE_ANON",
        "DRF_THROTTLE_RATE_USER",
        "DRF_THROTTLE_RATE_LOGIN",
    ):
        env.pop(key, None)
    for key, value in env_overrides.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value

    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(settings.BASE_DIR),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(completed.stdout.strip().splitlines()[-1])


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

    @override_settings(SECURE_SSL_REDIRECT=False)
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

    @override_settings(SECURE_SSL_REDIRECT=False)
    def test_health_check_rejects_post_method(self) -> None:
        """POST to health check endpoint must return 405 Method Not Allowed."""
        response = self.client.post(reverse("health-check"))
        self.assertEqual(response.status_code, 405)


class ProductionSecuritySettingsTests(SimpleTestCase):
    """Verify Phase 9.1 HTTPS, HSTS, cookie, cache, throttling, and renderer security configuration."""

    def setUp(self) -> None:
        cache.clear()

    def tearDown(self) -> None:
        cache.clear()

    def test_cache_and_drf_throttling_settings_configured(self) -> None:
        """LocMemCache MAX_ENTRIES=10000 and DRF throttle classes/rates must be configured."""
        default_cache = settings.CACHES["default"]
        self.assertEqual(default_cache["BACKEND"], "django.core.cache.backends.locmem.LocMemCache")
        self.assertEqual(default_cache["OPTIONS"]["MAX_ENTRIES"], 10000)

        self.assertEqual(
            settings.REST_FRAMEWORK["DEFAULT_THROTTLE_CLASSES"],
            [
                "rest_framework.throttling.AnonRateThrottle",
                "rest_framework.throttling.UserRateThrottle",
                "rest_framework.throttling.ScopedRateThrottle",
            ],
        )
        self.assertIn("anon", settings.REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"])
        self.assertIn("user", settings.REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"])
        self.assertIn("login", settings.REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"])

    def test_debug_true_preserves_local_development_defaults(self) -> None:
        """When DJANGO_DEBUG=True, HTTPS redirects, secure cookies, HSTS stay off and Browsable API stays enabled."""
        data = _inspect_settings_in_subprocess({"DJANGO_DEBUG": "True"})
        self.assertTrue(data["DEBUG"])
        self.assertFalse(data["SECURE_SSL_REDIRECT"])
        self.assertFalse(data["SESSION_COOKIE_SECURE"])
        self.assertFalse(data["CSRF_COOKIE_SECURE"])
        self.assertEqual(data["SECURE_HSTS_SECONDS"], 0)
        self.assertFalse(data["SECURE_HSTS_INCLUDE_SUBDOMAINS"])
        self.assertFalse(data["SECURE_HSTS_PRELOAD"])
        self.assertIsNone(data["SECURE_PROXY_SSL_HEADER"])
        self.assertFalse(data["HAS_DEFAULT_RENDERER_CLASSES"])

    def test_debug_false_uses_fail_closed_https_cookie_and_json_renderer_defaults(self) -> None:
        """When DEBUG=False, HTTPS redirect, secure cookies, and JSON-only renderer activate cleanly while HSTS stays 0."""
        data = _inspect_settings_in_subprocess(
            {
                "DJANGO_DEBUG": "False",
                "DJANGO_SECRET_KEY": "test-only-production-secret-key-for-deploy-checks-2026!",
            }
        )
        self.assertFalse(data["DEBUG"])
        self.assertTrue(data["SECURE_SSL_REDIRECT"])
        self.assertTrue(data["SESSION_COOKIE_SECURE"])
        self.assertTrue(data["CSRF_COOKIE_SECURE"])
        self.assertEqual(data["SECURE_HSTS_SECONDS"], 0)
        self.assertFalse(data["SECURE_HSTS_INCLUDE_SUBDOMAINS"])
        self.assertFalse(data["SECURE_HSTS_PRELOAD"])
        self.assertIsNone(data["SECURE_PROXY_SSL_HEADER"])
        self.assertTrue(data["SECURE_CONTENT_TYPE_NOSNIFF"])
        self.assertTrue(data["SESSION_COOKIE_HTTPONLY"])
        self.assertTrue(data["CSRF_COOKIE_HTTPONLY"])
        self.assertEqual(data["X_FRAME_OPTIONS"], "DENY")
        self.assertEqual(
            data["DEFAULT_RENDERER_CLASSES"],
            ["rest_framework.renderers.JSONRenderer"],
        )
        # Stage 1 initial HTTPS rollout: only security.W004 (HSTS=0) remains.
        self.assertEqual(data["deploy_warnings"], ["security.W004"])

    def test_staged_hsts_activation_clears_all_deploy_warnings(self) -> None:
        """Enabling verified HSTS settings clears all Django deployment security warnings."""
        data = _inspect_settings_in_subprocess(
            {
                "DJANGO_DEBUG": "False",
                "DJANGO_SECRET_KEY": "test-only-production-secret-key-for-deploy-checks-2026!",
                "DJANGO_SECURE_HSTS_SECONDS": "31536000",
                "DJANGO_SECURE_HSTS_INCLUDE_SUBDOMAINS": "True",
                "DJANGO_SECURE_HSTS_PRELOAD": "True",
                "DJANGO_SECURE_PROXY_SSL_HEADER": "HTTP_X_FORWARDED_PROTO,https",
                "DJANGO_DRF_NUM_PROXIES": "1",
            }
        )
        self.assertEqual(data["SECURE_HSTS_SECONDS"], 31536000)
        self.assertTrue(data["SECURE_HSTS_INCLUDE_SUBDOMAINS"])
        self.assertTrue(data["SECURE_HSTS_PRELOAD"])
        self.assertEqual(data["SECURE_PROXY_SSL_HEADER"], ["HTTP_X_FORWARDED_PROTO", "https"])
        self.assertEqual(data["NUM_PROXIES"], 1)
        self.assertEqual(data["deploy_warnings"], [])

    def test_hsts_companion_flags_stay_false_when_hsts_seconds_zero(self) -> None:
        """INCLUDE_SUBDOMAINS and PRELOAD stay False whenever SECURE_HSTS_SECONDS is 0."""
        data = _inspect_settings_in_subprocess(
            {
                "DJANGO_DEBUG": "False",
                "DJANGO_SECRET_KEY": "test-only-production-secret-key-for-deploy-checks-2026!",
                "DJANGO_SECURE_HSTS_SECONDS": "0",
                "DJANGO_SECURE_HSTS_INCLUDE_SUBDOMAINS": "True",
                "DJANGO_SECURE_HSTS_PRELOAD": "True",
            }
        )
        self.assertEqual(data["SECURE_HSTS_SECONDS"], 0)
        self.assertFalse(data["SECURE_HSTS_INCLUDE_SUBDOMAINS"])
        self.assertFalse(data["SECURE_HSTS_PRELOAD"])

    def test_env_helpers_validate_integers_proxy_headers_and_throttle_rates(self) -> None:
        """Helper parsers handle valid values and fail fast on invalid integer or proxy header specs."""
        with patch.dict(os.environ, {"TEST_INT": " 300 "}, clear=False):
            self.assertEqual(_get_int_env("TEST_INT", 0, min_value=0), 300)
        with patch.dict(os.environ, {"TEST_INT": ""}, clear=False):
            self.assertEqual(_get_int_env("TEST_INT", 42, min_value=0), 42)
        for bad_int in ("-1", "abc"):
            with patch.dict(os.environ, {"TEST_INT": bad_int}, clear=False):
                with self.assertRaises(ValueError):
                    _get_int_env("TEST_INT", 0, min_value=0)

        with patch.dict(os.environ, {"TEST_PROXY": "HTTP_X_FORWARDED_PROTO,https"}, clear=False):
            self.assertEqual(_get_proxy_ssl_header("TEST_PROXY"), ("HTTP_X_FORWARDED_PROTO", "https"))
        with patch.dict(os.environ, {"TEST_PROXY": ""}, clear=False):
            self.assertIsNone(_get_proxy_ssl_header("TEST_PROXY"))
        for bad_proxy in ("HTTP_X_FORWARDED_PROTO", "X_FORWARDED_PROTO,https", "HTTP_X_FORWARDED_PROTO,http"):
            with patch.dict(os.environ, {"TEST_PROXY": bad_proxy}, clear=False):
                with self.assertRaises(ValueError):
                    _get_proxy_ssl_header("TEST_PROXY")

        with patch.dict(os.environ, {"TEST_RATE": " 15/minute "}, clear=False):
            self.assertEqual(_get_throttle_rate_env("TEST_RATE", "10/minute"), "15/minute")
        with patch.dict(os.environ, {"TEST_RATE": "   "}, clear=False):
            self.assertEqual(_get_throttle_rate_env("TEST_RATE", "10/minute"), "10/minute")

    @override_settings(SECURE_SSL_REDIRECT=True)
    def test_https_redirect_enforced_for_http_and_bypassed_for_https(self) -> None:
        """SECURE_SSL_REDIRECT=True redirects plain HTTP to HTTPS and serves HTTPS normally."""
        http_resp = self.client.get(reverse("health-check"))
        self.assertEqual(http_resp.status_code, 301)
        self.assertEqual(http_resp["Location"], "https://testserver/api/health/")

        https_resp = self.client.get(reverse("health-check"), secure=True)
        self.assertEqual(https_resp.status_code, 200)

    def test_json_only_renderer_blocks_html_browsable_api(self) -> None:
        """With DEBUG=False, API views bind JSONRenderer only and never render Browsable API HTML."""
        script = (
            "import json, django; "
            "from django.test.utils import setup_test_environment; "
            "django.setup(); "
            "setup_test_environment(); "
            "from django.urls import reverse; "
            "from rest_framework.test import APIClient; "
            "client = APIClient(); "
            "html_resp = client.get(reverse('auth-me'), HTTP_ACCEPT='text/html'); "
            "json_resp = client.get(reverse('auth-me'), HTTP_ACCEPT='application/json'); "
            "print(json.dumps({"
            "'html_status': html_resp.status_code, "
            "'html_content_type': html_resp.headers.get('Content-Type'), "
            "'html_has_browsable': b'Django REST framework' in html_resp.content, "
            "'json_status': json_resp.status_code, "
            "'json_content_type': json_resp.headers.get('Content-Type'), "
            "'json_body': json_resp.json()"
            "}))"
        )
        env = os.environ.copy()
        env["DJANGO_SETTINGS_MODULE"] = "config.settings"
        env["DJANGO_DEBUG"] = "False"
        env["DJANGO_SECRET_KEY"] = "test-only-production-secret-key-for-deploy-checks-2026!"
        env["DJANGO_SECURE_SSL_REDIRECT"] = "False"

        completed = subprocess.run(
            [sys.executable, "-c", script],
            cwd=str(settings.BASE_DIR),
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(completed.returncode, 0, msg=completed.stderr)
        result = json.loads(completed.stdout.strip().splitlines()[-1])
        self.assertEqual(result["html_status"], 406)
        self.assertEqual(result["html_content_type"], "application/json")
        self.assertFalse(result["html_has_browsable"])
        self.assertEqual(result["json_status"], 401)
        self.assertEqual(result["json_content_type"], "application/json")
        self.assertIn("detail", result["json_body"])
