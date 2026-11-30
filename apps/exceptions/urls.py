"""URL routes for exception management listing, detail, and workflow APIs."""

from django.urls import path

from apps.exceptions.views import (
    ExceptionDetailView,
    ExceptionInvestigateView,
    ExceptionListView,
    ExceptionReopenView,
    ExceptionResolveView,
    ExceptionUpdateNotesView,
)

urlpatterns = [
    path("", ExceptionListView.as_view(), name="exception-list"),
    path("<int:pk>/", ExceptionDetailView.as_view(), name="exception-detail"),
    path(
        "<int:pk>/investigate/",
        ExceptionInvestigateView.as_view(),
        name="exception-investigate",
    ),
    path(
        "<int:pk>/notes/",
        ExceptionUpdateNotesView.as_view(),
        name="exception-notes",
    ),
    path(
        "<int:pk>/resolve/",
        ExceptionResolveView.as_view(),
        name="exception-resolve",
    ),
    path(
        "<int:pk>/reopen/",
        ExceptionReopenView.as_view(),
        name="exception-reopen",
    ),
]
