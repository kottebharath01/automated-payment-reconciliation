"""Root URL configuration for the Automated Payment Reconciliation System."""

from django.contrib import admin
from django.http import JsonResponse
from django.urls import include, path
from django.views.decorators.http import require_GET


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


urlpatterns = [
    path("admin/", admin.site.urls),
    path("api/health/", health_check, name="health-check"),
    path("api/", include("apps.users.urls")),
    path("api/imports/", include("apps.imports.urls")),
    path("api/payments/", include("apps.payments.urls")),
    path("api/reconciliation/", include("apps.reconciliation.urls")),
    path("api/exceptions/", include("apps.exceptions.urls")),
    path("api/reports/", include("apps.reports.urls")),
]
