"""API views for authentication and Admin-only user management."""

from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.users.models import User
from apps.users.permissions import CanManageTargetUser, IsAdminRole
from apps.users.serializers import (
    CreateFinanceUserSerializer,
    LoginSerializer,
    UpdateUserSerializer,
    UserSummarySerializer,
)
from apps.users.services import (
    authenticate_and_get_token,
    create_finance_user,
    get_users_queryset,
    logout_user,
    set_user_active_status,
    update_user_profile,
)
from apps.users.validators import validate_allowed_query_params

USERS_ALLOWED_QUERY_PARAMS = frozenset({"page", "role", "is_active"})


class LoginView(APIView):
    """Authenticate a user and issue a DRF Token."""

    permission_classes = [AllowAny]
    throttle_scope = "login"

    def post(self, request: Request) -> Response:
        serializer = LoginSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user, token = authenticate_and_get_token(
            username=serializer.validated_data["username"],
            password=serializer.validated_data["password"],
        )
        return Response(
            {
                "token": token.key,
                "user": UserSummarySerializer(user).data,
            },
            status=status.HTTP_200_OK,
        )


class LogoutView(APIView):
    """Revoke the current user's DRF Token."""

    permission_classes = [IsAuthenticated]

    def post(self, request: Request) -> Response:
        logout_user(user=request.user)
        return Response(
            {"detail": "Successfully logged out."},
            status=status.HTTP_200_OK,
        )


class CurrentUserView(APIView):
    """Return details for the currently authenticated user."""

    permission_classes = [IsAuthenticated]

    def get(self, request: Request) -> Response:
        return Response(
            UserSummarySerializer(request.user).data,
            status=status.HTTP_200_OK,
        )


class UserListCreateView(APIView):
    """List users or create a new FINANCE user (ADMIN only)."""

    permission_classes = [IsAdminRole]

    def get(self, request: Request) -> Response:
        validate_allowed_query_params(request, allowed=USERS_ALLOWED_QUERY_PARAMS)
        queryset = get_users_queryset(
            role=request.query_params.get("role"),
            is_active=request.query_params.get("is_active"),
        )

        paginator = PageNumberPagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        serializer = UserSummarySerializer(page, many=True)
        return paginator.get_paginated_response(serializer.data)

    def post(self, request: Request) -> Response:
        serializer = CreateFinanceUserSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        new_user = create_finance_user(
            acting_admin=request.user,
            validated_data=serializer.validated_data,
        )
        return Response(
            UserSummarySerializer(new_user).data,
            status=status.HTTP_201_CREATED,
        )


class UserDetailUpdateView(APIView):
    """Retrieve or update permitted fields on a user account (ADMIN only)."""

    permission_classes = [IsAdminRole, CanManageTargetUser]

    def get(self, request: Request, pk: int) -> Response:
        target_user = get_object_or_404(User, pk=pk)
        return Response(UserSummarySerializer(target_user).data, status=status.HTTP_200_OK)

    def patch(self, request: Request, pk: int) -> Response:
        target_user = get_object_or_404(User, pk=pk)
        self.check_object_permissions(request, target_user)
        serializer = UpdateUserSerializer(target_user, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        updated_user = update_user_profile(
            acting_admin=request.user,
            target_user=target_user,
            validated_data=serializer.validated_data,
        )
        return Response(UserSummarySerializer(updated_user).data, status=status.HTTP_200_OK)


class UserActivateView(APIView):
    """Activate a deactivated user account (ADMIN only)."""

    permission_classes = [IsAdminRole, CanManageTargetUser]

    def post(self, request: Request, pk: int) -> Response:
        target_user = get_object_or_404(User, pk=pk)
        self.check_object_permissions(request, target_user)
        updated_user = set_user_active_status(
            acting_admin=request.user,
            target_user=target_user,
            is_active=True,
        )
        return Response(UserSummarySerializer(updated_user).data, status=status.HTTP_200_OK)


class UserDeactivateView(APIView):
    """Deactivate an active user account and revoke its API token (ADMIN only)."""

    permission_classes = [IsAdminRole, CanManageTargetUser]

    def post(self, request: Request, pk: int) -> Response:
        target_user = get_object_or_404(User, pk=pk)
        self.check_object_permissions(request, target_user)
        updated_user = set_user_active_status(
            acting_admin=request.user,
            target_user=target_user,
            is_active=False,
        )
        return Response(UserSummarySerializer(updated_user).data, status=status.HTTP_200_OK)
