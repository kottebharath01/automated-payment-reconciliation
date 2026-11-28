"""URL routes for authentication and user management APIs."""

from django.urls import path

from apps.users.views import (
    CurrentUserView,
    LoginView,
    LogoutView,
    UserActivateView,
    UserDeactivateView,
    UserDetailUpdateView,
    UserListCreateView,
)

urlpatterns = [
    path("auth/login/", LoginView.as_view(), name="auth-login"),
    path("auth/logout/", LogoutView.as_view(), name="auth-logout"),
    path("auth/me/", CurrentUserView.as_view(), name="auth-me"),
    path("users/", UserListCreateView.as_view(), name="user-list-create"),
    path("users/<int:pk>/", UserDetailUpdateView.as_view(), name="user-detail-update"),
    path("users/<int:pk>/activate/", UserActivateView.as_view(), name="user-activate"),
    path("users/<int:pk>/deactivate/", UserDeactivateView.as_view(), name="user-deactivate"),
]
