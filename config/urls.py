"""Root URL configuration for the Automated Payment Reconciliation System."""

import logging

from django.contrib import admin
from django.db import connection
from django.http import JsonResponse
from django.urls import include, path
from django.views.decorators.http import require_GET

logger = logging.getLogger(__name__)


@require_GET
def health_check(request):
    """Return a minimal unauthenticated service health payload."""
    return JsonResponse(
        {
            "status": "ok",
            "service": "payment_reconciliation",
            "version": "v1",
        }
    )


def _database_unavailable_response() -> JsonResponse:
    """Return a generic HTTP 503 readiness payload without internal details."""
    return JsonResponse(
        {
            "status": "error",
            "database": "unavailable",
        },
        status=503,
    )


@require_GET
def readiness_check(request):
    """Verify PostgreSQL connectivity using a read-only SELECT 1 query."""
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            row = cursor.fetchone()
    except Exception as exc:
        logger.warning("Database readiness check failed (%s).", exc.__class__.__name__)
        return _database_unavailable_response()

    if not row or row[0] != 1:
        logger.warning("Database readiness check returned an unexpected SELECT 1 result.")
        return _database_unavailable_response()

    return JsonResponse(
        {
            "status": "ok",
            "database": "ok",
        },
        status=200,
    )


urlpatterns = [
    path("admin/", admin.site.urls),
    path("api/health/", health_check, name="health-check"),
    path("api/health/ready/", readiness_check, name="health-ready"),
    path("api/", include("apps.users.urls")),
    path("api/imports/", include("apps.imports.urls")),
    path("api/payments/", include("apps.payments.urls")),
    path("api/reconciliation/", include("apps.reconciliation.urls")),
    path("api/exceptions/", include("apps.exceptions.urls")),
    path("api/reports/", include("apps.reports.urls")),
]
