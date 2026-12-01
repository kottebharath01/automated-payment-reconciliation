"""API views for Business Transactions, Gateway Transactions, and Order Lookup."""

from django.db.models import Prefetch
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.pagination import PageNumberPagination
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.payments.models import (
    BankSettlement,
    BankSettlementItem,
    BusinessTransaction,
    GatewayTransaction,
)
from apps.payments.parsers import DecimalSafeJSONParser
from apps.payments.serializers import (
    BankSettlementDetailSerializer,
    BankSettlementItemSerializer,
    BankSettlementSerializer,
    BusinessTransactionSerializer,
    CreateBusinessTransactionSerializer,
    CreateGatewayTransactionSerializer,
    GatewayTransactionSerializer,
    OrderTransactionPairSerializer,
)
from apps.payments.services import (
    create_business_transaction,
    create_gateway_transaction,
    get_business_transactions_queryset,
    get_gateway_transactions_queryset,
    get_transactions_by_order_id,
)
from apps.payments.settlement_services import (
    get_bank_settlement_items_queryset,
    get_bank_settlements_queryset,
)
from apps.users.permissions import IsAdminOrFinanceRole
from apps.users.validators import validate_allowed_query_params

BUSINESS_TRANSACTIONS_ALLOWED_PARAMS = frozenset(
    {
        "page",
        "order_id",
        "business_transaction_id",
        "currency",
        "payment_status",
        "import_batch",
        "date_from",
        "date_to",
    }
)
GATEWAY_TRANSACTIONS_ALLOWED_PARAMS = frozenset(
    {
        "page",
        "order_id",
        "gateway_transaction_id",
        "currency",
        "payment_status",
        "import_batch",
        "date_from",
        "date_to",
    }
)
ORDER_LOOKUP_ALLOWED_PARAMS = frozenset({"order_id"})
BANK_SETTLEMENTS_ALLOWED_PARAMS = frozenset(
    {
        "page",
        "settlement_reference",
        "currency",
        "settlement_date",
        "date_from",
        "date_to",
        "import_batch",
    }
)
BANK_SETTLEMENT_ITEMS_ALLOWED_PARAMS = frozenset(
    {
        "page",
        "settlement_reference",
        "gateway_transaction_id",
        "currency",
        "settlement_date",
        "date_from",
        "date_to",
        "import_batch",
    }
)


class BusinessTransactionListCreateView(APIView):
    """List paginated Business Transactions or create a new one (ADMIN & FINANCE)."""

    permission_classes = [IsAdminOrFinanceRole]
    parser_classes = [DecimalSafeJSONParser]

    def get(self, request: Request) -> Response:
        validate_allowed_query_params(request, allowed=BUSINESS_TRANSACTIONS_ALLOWED_PARAMS)
        queryset = get_business_transactions_queryset(
            order_id=request.query_params.get("order_id"),
            business_transaction_id=request.query_params.get("business_transaction_id"),
            currency=request.query_params.get("currency"),
            payment_status=request.query_params.get("payment_status"),
            import_batch_id=request.query_params.get("import_batch"),
            date_from=request.query_params.get("date_from"),
            date_to=request.query_params.get("date_to"),
        )
        paginator = PageNumberPagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        serializer = BusinessTransactionSerializer(page, many=True)
        return paginator.get_paginated_response(serializer.data)

    def post(self, request: Request) -> Response:
        serializer = CreateBusinessTransactionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        txn = create_business_transaction(
            user=request.user,
            business_transaction_id=data["business_transaction_id"],
            order_id=data["order_id"],
            amount=data["amount"],
            currency=data["currency"],
            payment_status=data["payment_status"],
            transaction_date=data["transaction_date"],
            import_batch=data["import_batch_id"],
        )
        return Response(
            BusinessTransactionSerializer(txn).data,
            status=status.HTTP_201_CREATED,
        )


class BusinessTransactionDetailView(APIView):
    """Retrieve a single Business Transaction by ID (immutable; ADMIN & FINANCE)."""

    permission_classes = [IsAdminOrFinanceRole]

    def get(self, request: Request, pk: int) -> Response:
        txn = get_object_or_404(
            BusinessTransaction.objects.select_related("import_batch", "created_by"),
            pk=pk,
        )
        return Response(BusinessTransactionSerializer(txn).data, status=status.HTTP_200_OK)


class GatewayTransactionListCreateView(APIView):
    """List paginated Gateway Transactions or create a new one (ADMIN & FINANCE)."""

    permission_classes = [IsAdminOrFinanceRole]
    parser_classes = [DecimalSafeJSONParser]

    def get(self, request: Request) -> Response:
        validate_allowed_query_params(request, allowed=GATEWAY_TRANSACTIONS_ALLOWED_PARAMS)
        queryset = get_gateway_transactions_queryset(
            order_id=request.query_params.get("order_id"),
            gateway_transaction_id=request.query_params.get("gateway_transaction_id"),
            currency=request.query_params.get("currency"),
            payment_status=request.query_params.get("payment_status"),
            import_batch_id=request.query_params.get("import_batch"),
            date_from=request.query_params.get("date_from"),
            date_to=request.query_params.get("date_to"),
        )
        paginator = PageNumberPagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        serializer = GatewayTransactionSerializer(page, many=True)
        return paginator.get_paginated_response(serializer.data)

    def post(self, request: Request) -> Response:
        serializer = CreateGatewayTransactionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        txn = create_gateway_transaction(
            user=request.user,
            gateway_transaction_id=data["gateway_transaction_id"],
            order_id=data["order_id"],
            amount=data["amount"],
            currency=data["currency"],
            payment_status=data["payment_status"],
            transaction_date=data["transaction_date"],
            import_batch=data["import_batch_id"],
        )
        return Response(
            GatewayTransactionSerializer(txn).data,
            status=status.HTTP_201_CREATED,
        )


class GatewayTransactionDetailView(APIView):
    """Retrieve a single Gateway Transaction by ID (immutable; ADMIN & FINANCE)."""

    permission_classes = [IsAdminOrFinanceRole]

    def get(self, request: Request, pk: int) -> Response:
        txn = get_object_or_404(
            GatewayTransaction.objects.select_related("import_batch", "created_by"),
            pk=pk,
        )
        return Response(GatewayTransactionSerializer(txn).data, status=status.HTTP_200_OK)


class OrderTransactionLookupView(APIView):
    """Look up Business and Gateway transactions matched by `?order_id=` (ADMIN & FINANCE)."""

    permission_classes = [IsAdminOrFinanceRole]

    def get(self, request: Request) -> Response:
        validate_allowed_query_params(request, allowed=ORDER_LOOKUP_ALLOWED_PARAMS)
        pair = get_transactions_by_order_id(order_id=request.query_params.get("order_id"))
        return Response(
            OrderTransactionPairSerializer(pair).data,
            status=status.HTTP_200_OK,
        )


class BankSettlementListView(APIView):
    """List paginated Bank Settlements with optional filters (ADMIN & FINANCE)."""

    permission_classes = [IsAdminOrFinanceRole]

    def get(self, request: Request) -> Response:
        validate_allowed_query_params(request, allowed=BANK_SETTLEMENTS_ALLOWED_PARAMS)
        queryset = get_bank_settlements_queryset(
            settlement_reference=request.query_params.get("settlement_reference"),
            currency=request.query_params.get("currency"),
            settlement_date=request.query_params.get("settlement_date"),
            date_from=request.query_params.get("date_from"),
            date_to=request.query_params.get("date_to"),
            import_batch_id=request.query_params.get("import_batch"),
        )
        paginator = PageNumberPagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        serializer = BankSettlementSerializer(page, many=True)
        return paginator.get_paginated_response(serializer.data)


class BankSettlementDetailView(APIView):
    """Retrieve a single Bank Settlement and its ordered settlement items (ADMIN & FINANCE)."""

    permission_classes = [IsAdminOrFinanceRole]

    def get(self, request: Request, pk: int) -> Response:
        items_prefetch = Prefetch(
            "items",
            queryset=BankSettlementItem.objects.select_related("gateway_transaction").order_by(
                "row_number", "id"
            ),
        )
        settlement = get_object_or_404(
            get_bank_settlements_queryset().prefetch_related(items_prefetch),
            pk=pk,
        )
        return Response(
            BankSettlementDetailSerializer(settlement).data,
            status=status.HTTP_200_OK,
        )


class BankSettlementItemListView(APIView):
    """List paginated Bank Settlement Items with optional filters (ADMIN & FINANCE)."""

    permission_classes = [IsAdminOrFinanceRole]

    def get(self, request: Request) -> Response:
        validate_allowed_query_params(request, allowed=BANK_SETTLEMENT_ITEMS_ALLOWED_PARAMS)
        queryset = get_bank_settlement_items_queryset(
            settlement_reference=request.query_params.get("settlement_reference"),
            gateway_transaction_id=request.query_params.get("gateway_transaction_id"),
            currency=request.query_params.get("currency"),
            settlement_date=request.query_params.get("settlement_date"),
            date_from=request.query_params.get("date_from"),
            date_to=request.query_params.get("date_to"),
            import_batch_id=request.query_params.get("import_batch"),
        )
        paginator = PageNumberPagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        serializer = BankSettlementItemSerializer(page, many=True)
        return paginator.get_paginated_response(serializer.data)
