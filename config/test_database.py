"""Isolated unit tests for database selection precedence and Neon pooler safeguards."""

import os
from unittest.mock import patch

from django.test import SimpleTestCase

from config.database import build_database_config, get_database_config


class DatabaseConfigurationTests(SimpleTestCase):
    """Verify deterministic DB mode selection, pooler rejection, and SSL/option preservation."""

    DIRECT_NEON_URL = (
        "postgresql://recon_user:secret_pass@ep-calm-meadow-123456.c-8.us-east-2.aws.neon.tech:5432/"
        "reconcile_db?sslmode=require&channel_binding=require"
    )
    POOLED_NEON_URL = (
        "postgresql://recon_user:secret_pass@ep-calm-meadow-123456-pooler.c-8.us-east-2.aws.neon.tech:5432/"
        "reconcile_db?sslmode=require"
    )
    ORDINARY_POSTGRES_URL = (
        "postgres://app_user:secret_pass@pg-primary.internal.example.com:5433/app_db"
    )

    def test_use_local_database_true_selects_local_postgres_defaults(self) -> None:
        """USE_LOCAL_DATABASE=True selects local PostgreSQL settings without requiring URLs."""
        with patch.dict(os.environ, {"USE_LOCAL_DATABASE": "True"}, clear=True):
            cfg = build_database_config()

        self.assertEqual(cfg["ENGINE"], "django.db.backends.postgresql")
        self.assertEqual(cfg["NAME"], "payment_reconciliation_db")
        self.assertEqual(cfg["USER"], "payment_reconciliation_user")
        self.assertEqual(cfg["PASSWORD"], "")
        self.assertEqual(cfg["HOST"], "localhost")
        self.assertEqual(cfg["PORT"], "5432")
        self.assertFalse(cfg["ATOMIC_REQUESTS"])
        self.assertEqual(cfg["CONN_MAX_AGE"], 60)

    def test_use_local_database_true_takes_precedence_over_populated_urls(self) -> None:
        """USE_LOCAL_DATABASE=True ignores URL flags and even pooled URLs when set."""
        env = {
            "USE_LOCAL_DATABASE": "True",
            "USE_DIRECT_DATABASE_URL": "True",
            "DIRECT_DATABASE_URL": self.POOLED_NEON_URL,
            "DATABASE_URL": self.POOLED_NEON_URL,
            "DB_NAME": "local_custom_db",
            "DB_USER": "local_custom_user",
            "DB_PASSWORD": "local_custom_password",
            "DB_HOST": "127.0.0.1",
            "DB_PORT": "5433",
        }
        with patch.dict(os.environ, env, clear=True):
            cfg = build_database_config()

        self.assertEqual(cfg["NAME"], "local_custom_db")
        self.assertEqual(cfg["USER"], "local_custom_user")
        self.assertEqual(cfg["PASSWORD"], "local_custom_password")
        self.assertEqual(cfg["HOST"], "127.0.0.1")
        self.assertEqual(cfg["PORT"], "5433")
        self.assertEqual(cfg["CONN_MAX_AGE"], 60)
        self.assertFalse(cfg["ATOMIC_REQUESTS"])

    def test_use_direct_database_url_true_selects_direct_url_and_preserves_settings(self) -> None:
        """USE_LOCAL_DATABASE=False + USE_DIRECT_DATABASE_URL=True selects DIRECT_DATABASE_URL."""
        env = {
            "USE_LOCAL_DATABASE": "False",
            "USE_DIRECT_DATABASE_URL": "True",
            "DIRECT_DATABASE_URL": self.DIRECT_NEON_URL,
            "DATABASE_URL": self.POOLED_NEON_URL,
        }
        with patch.dict(os.environ, env, clear=True):
            cfg = build_database_config()

        self.assertEqual(cfg["ENGINE"], "django.db.backends.postgresql")
        self.assertEqual(cfg["NAME"], "reconcile_db")
        self.assertEqual(cfg["USER"], "recon_user")
        self.assertEqual(cfg["PASSWORD"], "secret_pass")
        self.assertEqual(cfg["HOST"], "ep-calm-meadow-123456.c-8.us-east-2.aws.neon.tech")
        self.assertEqual(cfg["PORT"], 5432)
        self.assertEqual(cfg["OPTIONS"], {"sslmode": "require", "channel_binding": "require"})
        self.assertFalse(cfg["ATOMIC_REQUESTS"])
        self.assertEqual(cfg["CONN_MAX_AGE"], 0)
        self.assertTrue(cfg["DISABLE_SERVER_SIDE_CURSORS"])

    def test_missing_or_empty_direct_database_url_raises_value_error(self) -> None:
        """Missing or blank DIRECT_DATABASE_URL fails fast when direct mode is enabled."""
        for env in (
            {"USE_LOCAL_DATABASE": "False", "USE_DIRECT_DATABASE_URL": "True"},
            {"USE_LOCAL_DATABASE": "False", "USE_DIRECT_DATABASE_URL": "True", "DIRECT_DATABASE_URL": "   "},
        ):
            with patch.dict(os.environ, env, clear=True):
                with self.assertRaisesRegex(ValueError, "DIRECT_DATABASE_URL is required"):
                    build_database_config()

    def test_use_direct_database_url_false_selects_database_url(self) -> None:
        """USE_LOCAL_DATABASE=False + USE_DIRECT_DATABASE_URL=False selects DATABASE_URL."""
        env = {
            "USE_LOCAL_DATABASE": "False",
            "USE_DIRECT_DATABASE_URL": "False",
            "DATABASE_URL": self.DIRECT_NEON_URL,
            "DIRECT_DATABASE_URL": self.POOLED_NEON_URL,
        }
        with patch.dict(os.environ, env, clear=True):
            cfg = build_database_config()

        self.assertEqual(cfg["HOST"], "ep-calm-meadow-123456.c-8.us-east-2.aws.neon.tech")
        self.assertEqual(cfg["NAME"], "reconcile_db")

    def test_missing_or_empty_database_url_raises_rather_than_falling_back_to_local(self) -> None:
        """When local mode is False and USE_DIRECT_DATABASE_URL is False, missing or blank DATABASE_URL fails."""
        for env in (
            {},
            {"USE_LOCAL_DATABASE": "False", "USE_DIRECT_DATABASE_URL": "False"},
            {"USE_LOCAL_DATABASE": "False", "USE_DIRECT_DATABASE_URL": "False", "DATABASE_URL": ""},
            {"USE_LOCAL_DATABASE": "False", "USE_DIRECT_DATABASE_URL": "False", "DATABASE_URL": "   "},
        ):
            with patch.dict(os.environ, env, clear=True):
                with self.assertRaisesRegex(ValueError, "DATABASE_URL is required"):
                    build_database_config()

    def test_use_local_database_boolean_parsing_valid_empty_and_invalid_values(self) -> None:
        """USE_LOCAL_DATABASE parses strict booleans, defaults on unset/empty, and rejects invalid text."""
        for truthy in ("true", "TRUE", " true "):
            with patch.dict(os.environ, {"USE_LOCAL_DATABASE": truthy}, clear=True):
                cfg = build_database_config()
                self.assertEqual(cfg["HOST"], "localhost")
                self.assertEqual(cfg["CONN_MAX_AGE"], 60)

        for falsy_or_default in (
            {"DATABASE_URL": self.DIRECT_NEON_URL},
            {"USE_LOCAL_DATABASE": "", "DATABASE_URL": self.DIRECT_NEON_URL},
            {"USE_LOCAL_DATABASE": "   ", "DATABASE_URL": self.DIRECT_NEON_URL},
            {"USE_LOCAL_DATABASE": "false", "DATABASE_URL": self.DIRECT_NEON_URL},
            {"USE_LOCAL_DATABASE": " false ", "DATABASE_URL": self.DIRECT_NEON_URL},
        ):
            with patch.dict(os.environ, falsy_or_default, clear=True):
                cfg = build_database_config()
                self.assertEqual(cfg["HOST"], "ep-calm-meadow-123456.c-8.us-east-2.aws.neon.tech")

        for invalid in ("1", "yes", "on", "ture", "invalid"):
            with patch.dict(
                os.environ,
                {"USE_LOCAL_DATABASE": invalid, "DATABASE_URL": self.DIRECT_NEON_URL},
                clear=True,
            ):
                with self.assertRaisesRegex(ValueError, "USE_LOCAL_DATABASE"):
                    build_database_config()

    def test_use_direct_database_url_boolean_parsing_valid_empty_and_invalid_values(self) -> None:
        """USE_DIRECT_DATABASE_URL parses strict booleans, defaults on unset/empty, and rejects invalid text."""
        for truthy in ("true", "TRUE", " true "):
            env = {
                "USE_LOCAL_DATABASE": "False",
                "USE_DIRECT_DATABASE_URL": truthy,
                "DIRECT_DATABASE_URL": self.DIRECT_NEON_URL,
                "DATABASE_URL": self.ORDINARY_POSTGRES_URL,
            }
            with patch.dict(os.environ, env, clear=True):
                cfg = build_database_config()
                self.assertEqual(cfg["HOST"], "ep-calm-meadow-123456.c-8.us-east-2.aws.neon.tech")

        for falsy_or_default in (
            {"USE_LOCAL_DATABASE": "False", "DATABASE_URL": self.ORDINARY_POSTGRES_URL},
            {"USE_LOCAL_DATABASE": "False", "USE_DIRECT_DATABASE_URL": "", "DATABASE_URL": self.ORDINARY_POSTGRES_URL},
            {"USE_LOCAL_DATABASE": "False", "USE_DIRECT_DATABASE_URL": "   ", "DATABASE_URL": self.ORDINARY_POSTGRES_URL},
            {"USE_LOCAL_DATABASE": "False", "USE_DIRECT_DATABASE_URL": "false", "DATABASE_URL": self.ORDINARY_POSTGRES_URL},
            {"USE_LOCAL_DATABASE": "False", "USE_DIRECT_DATABASE_URL": " false ", "DATABASE_URL": self.ORDINARY_POSTGRES_URL},
        ):
            with patch.dict(os.environ, falsy_or_default, clear=True):
                cfg = build_database_config()
                self.assertEqual(cfg["HOST"], "pg-primary.internal.example.com")

        for invalid in ("1", "yes", "on", "ture", "invalid"):
            env = {
                "USE_LOCAL_DATABASE": "False",
                "USE_DIRECT_DATABASE_URL": invalid,
                "DATABASE_URL": self.ORDINARY_POSTGRES_URL,
                "DIRECT_DATABASE_URL": self.DIRECT_NEON_URL,
            }
            with patch.dict(os.environ, env, clear=True):
                with self.assertRaisesRegex(ValueError, "USE_DIRECT_DATABASE_URL"):
                    build_database_config()

    def test_neon_pooler_hostnames_rejected_across_direct_and_standard_urls(self) -> None:
        """Neon '-pooler.' endpoints are rejected in both DATABASE_URL and DIRECT_DATABASE_URL."""
        for env in (
            {
                "USE_LOCAL_DATABASE": "False",
                "USE_DIRECT_DATABASE_URL": "False",
                "DATABASE_URL": self.POOLED_NEON_URL,
            },
            {
                "USE_LOCAL_DATABASE": "False",
                "USE_DIRECT_DATABASE_URL": "True",
                "DIRECT_DATABASE_URL": self.POOLED_NEON_URL.replace("-pooler.", "-POOLER."),
            },
        ):
            with patch.dict(os.environ, env, clear=True):
                with self.assertRaisesRegex(ValueError, "direct/session-affine"):
                    build_database_config()

    def test_ordinary_direct_postgres_hostname_accepted(self) -> None:
        """Non-Neon direct PostgreSQL hostnames are accepted with default sslmode=require."""
        cfg = get_database_config(self.ORDINARY_POSTGRES_URL)
        self.assertEqual(cfg["HOST"], "pg-primary.internal.example.com")
        self.assertEqual(cfg["PORT"], 5433)
        self.assertEqual(cfg["NAME"], "app_db")
        self.assertEqual(cfg["OPTIONS"]["sslmode"], "require")
        self.assertFalse(cfg["ATOMIC_REQUESTS"])
        self.assertEqual(cfg["CONN_MAX_AGE"], 0)
        self.assertTrue(cfg["DISABLE_SERVER_SIDE_CURSORS"])

    def test_unsupported_url_schemes_rejected(self) -> None:
        """Non-PostgreSQL URL schemes are rejected cleanly."""
        for bad_url in (
            "mysql://user:pass@db.example.com:3306/app_db",
            "sqlite:///tmp/local.db",
            "http://user:pass@db.example.com/app_db",
        ):
            with self.assertRaisesRegex(ValueError, "Only PostgreSQL connection URLs are supported"):
                get_database_config(bad_url)

    def test_incomplete_urls_rejected(self) -> None:
        """URLs missing host, username, password, or database name are rejected."""
        for incomplete_url in (
            "postgresql://user:pass@db.example.com/",
            "postgresql://user@db.example.com/app_db",
            "postgresql://:pass@db.example.com/app_db",
            "postgresql://user:pass@/app_db",
        ):
            with self.assertRaisesRegex(ValueError, "Incomplete PostgreSQL connection URL"):
                get_database_config(incomplete_url)

    def test_insecure_ssl_modes_rejected_and_valid_ssl_modes_accepted(self) -> None:
        """Only sslmode in ('require', 'verify-ca', 'verify-full') is allowed."""
        base = "postgresql://user:pass@db.example.com:5432/app_db"
        for insecure_mode in ("disable", "allow", "prefer", "invalid"):
            with self.assertRaisesRegex(ValueError, "Insecure SSL configuration"):
                get_database_config(f"{base}?sslmode={insecure_mode}")

        for valid_mode in ("require", "verify-ca", "verify-full"):
            cfg = get_database_config(f"{base}?sslmode={valid_mode}")
            self.assertEqual(cfg["OPTIONS"]["sslmode"], valid_mode)
