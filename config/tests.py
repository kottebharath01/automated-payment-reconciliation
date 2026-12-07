"""Phase 1 and Phase 9.1 configuration and security verification tests."""

import json
import os
import re
import subprocess
import sys
from unittest.mock import MagicMock, patch
from urllib.parse import urljoin

from django.conf import settings
from django.core.cache import cache
from django.db import DatabaseError, OperationalError
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from config.settings import (
    _get_allowed_hosts,
    _get_bool_env,
    _get_csrf_trusted_origins,
    _get_int_env,
    _get_proxy_ssl_header,
    _get_throttle_rate_env,
)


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
        "'ALLOWED_HOSTS': settings.ALLOWED_HOSTS, "
        "'CSRF_TRUSTED_ORIGINS': settings.CSRF_TRUSTED_ORIGINS, "
        "'SECURE_SSL_REDIRECT': settings.SECURE_SSL_REDIRECT, "
        "'SECURE_REDIRECT_EXEMPT': settings.SECURE_REDIRECT_EXEMPT, "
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
        "'MIDDLEWARE': settings.MIDDLEWARE, "
        "'STORAGES': settings.STORAGES, "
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
        "DJANGO_ALLOWED_HOSTS",
        "DJANGO_CSRF_TRUSTED_ORIGINS",
        "RENDER_EXTERNAL_HOSTNAME",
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

    def test_whitenoise_middleware_and_static_storage_configured(self) -> None:
        """WhiteNoiseMiddleware immediately follows SecurityMiddleware with CompressedManifestStaticFilesStorage."""
        middleware = list(settings.MIDDLEWARE)
        security_index = middleware.index("django.middleware.security.SecurityMiddleware")
        self.assertEqual(middleware[security_index + 1], "whitenoise.middleware.WhiteNoiseMiddleware")
        self.assertEqual(
            settings.STORAGES["staticfiles"]["BACKEND"],
            "whitenoise.storage.CompressedManifestStaticFilesStorage",
        )
        self.assertEqual(settings.STATIC_ROOT, settings.BASE_DIR / "staticfiles")
        self.assertEqual(settings.STATIC_URL, "/static/")
        self.assertTrue(settings.STATIC_URL.startswith("/"))
        self.assertTrue(settings.STATIC_URL.endswith("/"))

    @override_settings(DEBUG=True)
    def test_admin_login_html_renders_root_relative_static_urls(self) -> None:
        """Admin login page must emit /static/ URLs rather than relative static/ or admin/login/static/ paths."""
        response = self.client.get("/admin/login/")
        self.assertEqual(response.status_code, 200)
        html = response.content.decode("utf-8")

        self.assertNotIn('href="static/', html)
        self.assertNotIn('src="static/', html)
        self.assertNotIn("admin/login/static/", html)

        asset_urls = re.findall(r'(?:href|src)="([^"]*static/[^"]*)"', html)
        self.assertTrue(asset_urls, "Expected static asset references in /admin/login/ HTML.")
        self.assertTrue(
            any(url.startswith("/static/admin/css/") for url in asset_urls),
            f"Expected /static/admin/css/ link in admin login HTML, got: {asset_urls}",
        )
        for url in asset_urls:
            self.assertTrue(
                url.startswith("/static/"),
                f"Static asset URL must start with '/static/', got '{url}'.",
            )
            self.assertNotIn("admin/login/static/", url)
            resolved = urljoin("https://example.com/admin/login/", url)
            self.assertTrue(
                resolved.startswith("https://example.com/static/"),
                f"Resolved static asset URL drifted into page path: '{resolved}'.",
            )

    def test_get_allowed_hosts_parses_render_and_custom_hosts_and_rejects_wildcard(self) -> None:
        """ALLOWED_HOSTS parser handles Render hostnames, deduplication, defaults, and '*' rejection."""
        clean_env = os.environ.copy()
        clean_env.pop("DJANGO_ALLOWED_HOSTS", None)
        clean_env.pop("RENDER_EXTERNAL_HOSTNAME", None)
        with patch.dict(os.environ, clean_env, clear=True):
            self.assertEqual(_get_allowed_hosts(), ["localhost", "127.0.0.1"])

        with patch.dict(
            os.environ,
            {"DJANGO_ALLOWED_HOSTS": "", "RENDER_EXTERNAL_HOSTNAME": ""},
            clear=False,
        ):
            self.assertEqual(_get_allowed_hosts(), [])

        with patch.dict(
            os.environ,
            {
                "DJANGO_ALLOWED_HOSTS": " app.example.com , pay.onrender.com , app.example.com ",
                "RENDER_EXTERNAL_HOSTNAME": " pay.onrender.com ",
            },
            clear=False,
        ):
            self.assertEqual(
                _get_allowed_hosts(),
                ["app.example.com", "pay.onrender.com"],
            )

        with patch.dict(
            os.environ,
            {"DJANGO_ALLOWED_HOSTS": "app.example.com", "RENDER_EXTERNAL_HOSTNAME": "svc.onrender.com"},
            clear=False,
        ):
            self.assertEqual(
                _get_allowed_hosts(),
                ["app.example.com", "svc.onrender.com"],
            )

        for invalid_hosts in (
            {"DJANGO_ALLOWED_HOSTS": "*", "RENDER_EXTERNAL_HOSTNAME": ""},
            {"DJANGO_ALLOWED_HOSTS": "app.example.com,*", "RENDER_EXTERNAL_HOSTNAME": ""},
            {"DJANGO_ALLOWED_HOSTS": "", "RENDER_EXTERNAL_HOSTNAME": "*"},
        ):
            with patch.dict(os.environ, invalid_hosts, clear=False):
                with self.assertRaises(ValueError):
                    _get_allowed_hosts()

    def test_get_csrf_trusted_origins_validates_https_origins(self) -> None:
        """DJANGO_CSRF_TRUSTED_ORIGINS parses valid HTTPS origins and rejects malformed/insecure entries."""
        with patch.dict(os.environ, {"DJANGO_CSRF_TRUSTED_ORIGINS": ""}, clear=False):
            self.assertEqual(_get_csrf_trusted_origins(), [])

        with patch.dict(os.environ, {"DJANGO_CSRF_TRUSTED_ORIGINS": "   "}, clear=False):
            self.assertEqual(_get_csrf_trusted_origins(), [])

        with patch.dict(
            os.environ,
            {"DJANGO_CSRF_TRUSTED_ORIGINS": "https://svc.onrender.com"},
            clear=False,
        ):
            self.assertEqual(_get_csrf_trusted_origins(), ["https://svc.onrender.com"])

        with patch.dict(
            os.environ,
            {"DJANGO_CSRF_TRUSTED_ORIGINS": " https://svc.onrender.com , , https://app.example.com "},
            clear=False,
        ):
            self.assertEqual(
                _get_csrf_trusted_origins(),
                ["https://svc.onrender.com", "https://app.example.com"],
            )

        for invalid in (
            "http://svc.onrender.com",
            "*",
            "https://*",
            "https://",
            "https://svc.onrender.com/api",
            "https://svc.onrender.com?x=1",
            "https://svc.onrender.com#frag",
            "svc.onrender.com",
        ):
            with patch.dict(os.environ, {"DJANGO_CSRF_TRUSTED_ORIGINS": invalid}, clear=False):
                with self.assertRaises(ValueError):
                    _get_csrf_trusted_origins()

    def test_production_render_hosts_csrf_and_health_exempt_via_subprocess(self) -> None:
        """Production settings resolve Render host, CSRF origins, and health-check SSL redirect exemption."""
        data = _inspect_settings_in_subprocess(
            {
                "DJANGO_DEBUG": "False",
                "DJANGO_SECRET_KEY": "test-only-production-secret-key-for-deploy-checks-2026!",
                "DJANGO_ALLOWED_HOSTS": "api.example.com",
                "RENDER_EXTERNAL_HOSTNAME": "payment-reconciliation.onrender.com",
                "DJANGO_CSRF_TRUSTED_ORIGINS": "https://payment-reconciliation.onrender.com,https://api.example.com",
            }
        )
        self.assertEqual(
            data["ALLOWED_HOSTS"],
            ["api.example.com", "payment-reconciliation.onrender.com"],
        )
        self.assertEqual(
            data["CSRF_TRUSTED_ORIGINS"],
            ["https://payment-reconciliation.onrender.com", "https://api.example.com"],
        )
        self.assertTrue(data["SECURE_SSL_REDIRECT"])
        self.assertEqual(data["SECURE_REDIRECT_EXEMPT"], [r"^api/health/$"])

        no_redirect = _inspect_settings_in_subprocess(
            {
                "DJANGO_DEBUG": "False",
                "DJANGO_SECRET_KEY": "test-only-production-secret-key-for-deploy-checks-2026!",
                "DJANGO_SECURE_SSL_REDIRECT": "False",
            }
        )
        self.assertFalse(no_redirect["SECURE_SSL_REDIRECT"])
        self.assertEqual(no_redirect["SECURE_REDIRECT_EXEMPT"], [])

    def test_production_health_check_exempt_from_http_redirect_while_api_and_admin_redirect(self) -> None:
        """In production mode, plain HTTP /api/health/ returns 200 while other endpoints redirect 301 to HTTPS."""
        script = (
            "import json, django; "
            "from django.test.utils import setup_test_environment; "
            "django.setup(); "
            "setup_test_environment(); "
            "from django.test import Client; "
            "client = Client(HTTP_HOST='payment-reconciliation.onrender.com'); "
            "health_http = client.get('/api/health/'); "
            "health_https = client.get('/api/health/', HTTP_X_FORWARDED_PROTO='https'); "
            "api_http = client.get('/api/auth/me/'); "
            "admin_http = client.get('/admin/login/'); "
            "print(json.dumps({"
            "'health_http_status': health_http.status_code, "
            "'health_http_json': health_http.json(), "
            "'health_https_status': health_https.status_code, "
            "'api_http_status': api_http.status_code, "
            "'api_http_location': api_http.headers.get('Location'), "
            "'admin_http_status': admin_http.status_code, "
            "'admin_http_location': admin_http.headers.get('Location')"
            "}))"
        )
        env = os.environ.copy()
        env["DJANGO_SETTINGS_MODULE"] = "config.settings"
        env["DJANGO_DEBUG"] = "False"
        env["DJANGO_SECRET_KEY"] = "test-only-production-secret-key-for-deploy-checks-2026!"
        env["RENDER_EXTERNAL_HOSTNAME"] = "payment-reconciliation.onrender.com"
        for key in (
            "DJANGO_ALLOWED_HOSTS",
            "DJANGO_CSRF_TRUSTED_ORIGINS",
            "DJANGO_SECURE_SSL_REDIRECT",
            "DJANGO_SECURE_PROXY_SSL_HEADER",
        ):
            env.pop(key, None)

        completed = subprocess.run(
            [sys.executable, "-c", script],
            cwd=str(settings.BASE_DIR),
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(completed.returncode, 0, msg=completed.stderr)
        result = json.loads(completed.stdout.strip().splitlines()[-1])
        self.assertEqual(result["health_http_status"], 200)
        self.assertEqual(
            result["health_http_json"],
            {"status": "ok", "service": "payment_reconciliation", "version": "v1"},
        )
        self.assertEqual(result["health_https_status"], 200)
        self.assertEqual(result["api_http_status"], 301)
        self.assertEqual(
            result["api_http_location"],
            "https://payment-reconciliation.onrender.com/api/auth/me/",
        )
        self.assertEqual(result["admin_http_status"], 301)
        self.assertEqual(
            result["admin_http_location"],
            "https://payment-reconciliation.onrender.com/admin/login/",
        )


class ReadinessHealthCheckTests(TestCase):
    """Verify read-only PostgreSQL readiness endpoint behavior, safety, and isolation."""

    @override_settings(SECURE_SSL_REDIRECT=False)
    def test_readiness_endpoint_succeeds_with_real_database(self) -> None:
        """Unauthenticated GET /api/health/ready/ executes SELECT 1 and returns HTTP 200 JSON."""
        url = reverse("health-ready")
        for _ in range(2):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(
                response.json(),
                {"status": "ok", "database": "ok"},
            )

    @override_settings(SECURE_SSL_REDIRECT=False)
    def test_readiness_endpoint_connection_failure_returns_503_without_leaking_secrets(self) -> None:
        """Database connection failures return generic HTTP 503 JSON and never expose credentials or hostnames."""
        sensitive_message = (
            "connection failed: postgresql://secret_user:super_secret_pw@ep-secret-host.neon.tech:5432/"
            "prod_db?sslmode=require"
        )
        with (
            patch("config.urls.connection.cursor", side_effect=OperationalError(sensitive_message)),
            self.assertLogs("config.urls", level="WARNING") as captured_logs,
        ):
            response = self.client.get(reverse("health-ready"))

        self.assertEqual(response.status_code, 503)
        self.assertEqual(
            response.json(),
            {"status": "error", "database": "unavailable"},
        )
        body_text = response.content.decode("utf-8")
        log_text = "\n".join(captured_logs.output)
        for forbidden in ("secret_user", "super_secret_pw", "ep-secret-host", "neon.tech", "prod_db", "sslmode"):
            self.assertNotIn(forbidden, body_text)
            self.assertNotIn(forbidden, log_text)

    @override_settings(SECURE_SSL_REDIRECT=False)
    def test_readiness_endpoint_sql_failure_closes_cursor_and_returns_503(self) -> None:
        """SQL execution failures exit cursor cleanly, return HTTP 503 JSON, and hide internal error text."""
        mock_cursor = MagicMock()
        mock_cursor.execute.side_effect = DatabaseError("SELECT failed password=hidden_pw host=internal-pg.local")
        mock_cm = MagicMock()
        mock_cm.__enter__.return_value = mock_cursor
        mock_cm.__exit__.return_value = False

        with (
            patch("config.urls.connection.cursor", return_value=mock_cm),
            self.assertLogs("config.urls", level="WARNING") as captured_logs,
        ):
            response = self.client.get(reverse("health-ready"))

        mock_cursor.execute.assert_called_once_with("SELECT 1")
        mock_cm.__exit__.assert_called_once()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(
            response.json(),
            {"status": "error", "database": "unavailable"},
        )
        body_text = response.content.decode("utf-8")
        log_text = "\n".join(captured_logs.output)
        for forbidden in ("hidden_pw", "internal-pg.local", "SELECT failed"):
            self.assertNotIn(forbidden, body_text)
            self.assertNotIn(forbidden, log_text)

    @override_settings(SECURE_SSL_REDIRECT=False)
    def test_readiness_endpoint_rejects_post_method(self) -> None:
        """POST /api/health/ready/ must return 405 Method Not Allowed."""
        response = self.client.post(reverse("health-ready"))
        self.assertEqual(response.status_code, 405)

    @override_settings(SECURE_SSL_REDIRECT=False)
    def test_liveness_health_endpoint_remains_unchanged_even_if_db_unavailable(self) -> None:
        """Existing GET /api/health/ remains unaffected and does not touch the database."""
        with patch("config.urls.connection.cursor", side_effect=OperationalError("db down")):
            response = self.client.get(reverse("health-check"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {"status": "ok", "service": "payment_reconciliation", "version": "v1"},
        )
