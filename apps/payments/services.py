"""Service layer for Business and Gateway payment transaction management."""

import logging
from typing import Any

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from psycopg import errors as psycopg_errors
from rest_framework import status
from rest_framework.exceptions import APIException, NotFound, ValidationError

from apps.imports.models import ImportBatch
from apps.payments.models import BusinessTransaction, GatewayTransaction
from apps.payments.validators import (
    validate_import_batch_eligibility,
    validate_monetary_amount,
    validate_payment_currency,
    validate_payment_datetime,
    validate_transaction_identifier,
    validate_transaction_status,
)
from apps.users.audit_services import record_audit_log
from apps.users.models import User
from apps.users.permissions import IsAdminOrFinanceRole, require_active_user_actor

logger = logging.getLogger(__name__)

BUSINESS_UNIQUE_CONSTRAINTS = frozenset(
    {
        "business_transactions_order_id_key",
        "business_transactions_business_transaction_id_key",
    }
)
GATEWAY_UNIQUE_CONSTRAINTS = frozenset(
    {
        "gateway_transactions_order_id_key",
        "gateway_transactions_gateway_transaction_id_key",
    }
)
BANK_SETTLEMENT_REF_UNIQUE_CONSTRAINTS = frozenset(
    {
        "bank_settlements_settlement_reference_key",
    }
)
BANK_SETTLEMENT_ITEM_UNIQUE_CONSTRAINTS = frozenset(
    {
        "payments_bank_item_unique_settle_gw",
    }
)


def is_expected_unique_violation(
    exc: IntegrityError,
    *,
    expected_constraints: frozenset[str],
) -> bool:
    """
    Return True only for a PostgreSQL UniqueViolation (23505) on expected constraints.

    Unrelated IntegrityErrors (FK, CHECK, NOT NULL, or unique violations on other
    tables such as audit_logs) return False so they propagate without being masked
    as HTTP 409 duplicate transaction conflicts.
    """
    cause = getattr(exc, "__cause__", None)
    if cause is None:
        return False
    sqlstate = getattr(cause, "sqlstate", None)
    if (
        not isinstance(cause, psycopg_errors.UniqueViolation)
        or sqlstate != "23505"
    ):
        return False
    diag = getattr(cause, "diag", None)
    constraint_name = getattr(diag, "constraint_name", None) if diag is not None else None
    return constraint_name in expected_constraints


_is_expected_unique_violation = is_expected_unique_violation


class DuplicateTransactionError(APIException):
    """Raised when a duplicate order_id or transaction ID conflicts with an existing record."""

    status_code = status.HTTP_409_CONFLICT
    default_detail = "A payment transaction with this identifier or order_id already exists."
    default_code = "duplicate_transaction"


def _to_drf_validation_error(
    exc: DjangoValidationError,
    *,
    field_name: str | None = None,
) -> ValidationError:
    """Convert a Django ValidationError into a DRF ValidationError (HTTP 400)."""
    if hasattr(exc, "message_dict"):
        return ValidationError(exc.message_dict)
    if field_name:
        return ValidationError({field_name: exc.messages})
    return ValidationError({"detail": exc.messages})


def _log_duplicate_rejection(
    *,
    user,
    action: str,
    entity_type: str,
    order_id: str,
    txn_id_field: str,
    txn_id_value: str,
    reason: str,
) -> None:
    """Record a warning log and persistent AuditLog for a rejected duplicate transaction."""
    actor_name = getattr(user, "username", "system")
    logger.warning(
        "Duplicate %s rejected: order_id='%s' %s='%s' user='%s' reason='%s'.",
        entity_type,
        order_id,
        txn_id_field,
        txn_id_value,
        actor_name,
        reason,
    )
    record_audit_log(
        user=user,
        action=action,
        entity_type=entity_type,
        entity_id="",
        description=(
            f"Rejected duplicate {entity_type} for order_id '{order_id}' "
            f"({txn_id_field}='{txn_id_value}') by '{actor_name}'."
        ),
        metadata={
            "order_id": order_id,
            txn_id_field: txn_id_value,
            "reason": reason,
        },
    )


def validate_payment_transaction_fields(
    *,
    txn_id_field: str,
    txn_id_value: Any,
    order_id: Any,
    amount: Any,
    currency: Any,
    payment_status: Any,
    transaction_date: Any,
) -> dict[str, Any]:
    """Validate and normalize core payment transaction fields using shared domain validators."""
    try:
        cleaned_txn_id = validate_transaction_identifier(txn_id_value, field_name=txn_id_field)
    except DjangoValidationError as exc:
        raise _to_drf_validation_error(exc, field_name=txn_id_field) from exc

    try:
        cleaned_order_id = validate_transaction_identifier(order_id, field_name="order_id")
    except DjangoValidationError as exc:
        raise _to_drf_validation_error(exc, field_name="order_id") from exc

    try:
        cleaned_amount = validate_monetary_amount(
            amount,
            field_name="amount",
            allow_zero=False,
            allow_negative=False,
        )
    except DjangoValidationError as exc:
        raise _to_drf_validation_error(exc, field_name="amount") from exc

    try:
        cleaned_currency = validate_payment_currency(currency)
    except DjangoValidationError as exc:
        raise _to_drf_validation_error(exc, field_name="currency") from exc

    try:
        cleaned_status = validate_transaction_status(payment_status)
    except DjangoValidationError as exc:
        raise _to_drf_validation_error(exc, field_name="payment_status") from exc

    try:
        cleaned_date = validate_payment_datetime(transaction_date, field_name="transaction_date")
    except DjangoValidationError as exc:
        raise _to_drf_validation_error(exc, field_name="transaction_date") from exc

    return {
        txn_id_field: cleaned_txn_id,
        "order_id": cleaned_order_id,
        "amount": cleaned_amount,
        "currency": cleaned_currency,
        "payment_status": cleaned_status,
        "transaction_date": cleaned_date,
    }


def build_payment_created_audit_entry(
    *,
    txn,
    txn_id_field: str,
    created_action: str,
    entity_type: str,
    entity_label: str,
    user,
    cleaned_fields: dict[str, Any],
    import_batch: ImportBatch | None = None,
) -> dict[str, Any]:
    """Build the standardized AuditLog payload for a newly created payment transaction."""
    cleaned_txn_id = cleaned_fields[txn_id_field]
    cleaned_order_id = cleaned_fields["order_id"]
    cleaned_currency = cleaned_fields["currency"]
    cleaned_status = cleaned_fields["payment_status"]
    return {
        "user": user,
        "action": created_action,
        "entity_type": entity_type,
        "entity_id": txn.id,
        "description": (
            f"Created {entity_label} #{txn.id} ({txn_id_field}='{cleaned_txn_id}', "
            f"order_id='{cleaned_order_id}', {cleaned_currency} {txn.amount:.2f})."
        ),
        "metadata": {
            txn_id_field: cleaned_txn_id,
            "order_id": cleaned_order_id,
            "amount": f"{txn.amount:.2f}",
            "currency": cleaned_currency,
            "payment_status": cleaned_status,
            "import_batch_id": import_batch.id if import_batch else None,
        },
    }


def persist_payment_transaction_record(
    *,
    model_class: type[BusinessTransaction] | type[GatewayTransaction],
    txn_id_field: str,
    created_action: str,
    entity_type: str,
    entity_label: str,
    user,
    cleaned_fields: dict[str, Any],
    import_batch: ImportBatch | None = None,
    allow_processing_batch: bool = False,
):
    """Validate model invariants, save a transaction record, and write its AuditLog atomically."""
    txn = model_class(
        **cleaned_fields,
        import_batch=import_batch,
        created_by=user,
    )
    try:
        if allow_processing_batch:
            # During active CSV ingestion the locked batch is still PROCESSING; run field
            # checks, domain invariants, and constraints while deferring COMPLETED eligibility.
            txn.full_clean_for_processing_batch()
        else:
            txn.full_clean(validate_unique=False)
    except DjangoValidationError as exc:
        raise _to_drf_validation_error(exc) from exc

    txn.save()

    record_audit_log(
        **build_payment_created_audit_entry(
            txn=txn,
            txn_id_field=txn_id_field,
            created_action=created_action,
            entity_type=entity_type,
            entity_label=entity_label,
            user=user,
            cleaned_fields=cleaned_fields,
            import_batch=import_batch,
        )
    )
    return txn


def _create_payment_transaction(
    *,
    model_class: type[BusinessTransaction] | type[GatewayTransaction],
    txn_id_field: str,
    expected_source_type: str,
    expected_unique_constraints: frozenset[str],
    created_action: str,
    duplicate_action: str,
    entity_type: str,
    entity_label: str,
    user,
    txn_id_value: Any,
    order_id: Any,
    amount: Any,
    currency: Any,
    payment_status: Any,
    transaction_date: Any,
    import_batch: ImportBatch | None = None,
):
    """Validate actor, inputs, enforce uniqueness (HTTP 409), persist transaction, and log atomically."""
    validated_user = require_active_user_actor(
        user,
        allowed_roles=(User.Role.ADMIN, User.Role.FINANCE),
        message=IsAdminOrFinanceRole.message,
    )
    cleaned_fields = validate_payment_transaction_fields(
        txn_id_field=txn_id_field,
        txn_id_value=txn_id_value,
        order_id=order_id,
        amount=amount,
        currency=currency,
        payment_status=payment_status,
        transaction_date=transaction_date,
    )
    cleaned_txn_id = cleaned_fields[txn_id_field]
    cleaned_order_id = cleaned_fields["order_id"]
    cleaned_currency = cleaned_fields["currency"]
    cleaned_status = cleaned_fields["payment_status"]

    if import_batch is not None:
        try:
            validate_import_batch_eligibility(
                import_batch,
                expected_source_type=expected_source_type,
            )
        except DjangoValidationError as exc:
            raise _to_drf_validation_error(exc, field_name="import_batch") from exc

    if model_class.objects.filter(order_id=cleaned_order_id).exists():
        reason = f"Duplicate order_id '{cleaned_order_id}'."
        _log_duplicate_rejection(
            user=validated_user,
            action=duplicate_action,
            entity_type=entity_type,
            order_id=cleaned_order_id,
            txn_id_field=txn_id_field,
            txn_id_value=cleaned_txn_id,
            reason=reason,
        )
        raise DuplicateTransactionError(
            detail=f"A {entity_label} for order_id '{cleaned_order_id}' already exists."
        )

    if model_class.objects.filter(**{txn_id_field: cleaned_txn_id}).exists():
        reason = f"Duplicate {txn_id_field} '{cleaned_txn_id}'."
        _log_duplicate_rejection(
            user=validated_user,
            action=duplicate_action,
            entity_type=entity_type,
            order_id=cleaned_order_id,
            txn_id_field=txn_id_field,
            txn_id_value=cleaned_txn_id,
            reason=reason,
        )
        raise DuplicateTransactionError(
            detail=f"A {entity_label} with {txn_id_field} '{cleaned_txn_id}' already exists."
        )

    # Catch IntegrityError OUTSIDE transaction.atomic() so concurrent unique conflicts
    # roll back cleanly before persisting the duplicate rejection AuditLog entry.
    try:
        with transaction.atomic():
            txn = persist_payment_transaction_record(
                model_class=model_class,
                txn_id_field=txn_id_field,
                created_action=created_action,
                entity_type=entity_type,
                entity_label=entity_label,
                user=validated_user,
                cleaned_fields=cleaned_fields,
                import_batch=import_batch,
                allow_processing_batch=False,
            )
    except IntegrityError as exc:
        if not is_expected_unique_violation(
            exc,
            expected_constraints=expected_unique_constraints,
        ):
            raise
        _log_duplicate_rejection(
            user=validated_user,
            action=duplicate_action,
            entity_type=entity_type,
            order_id=cleaned_order_id,
            txn_id_field=txn_id_field,
            txn_id_value=cleaned_txn_id,
            reason="Database unique constraint conflict.",
        )
        raise DuplicateTransactionError(
            detail=(
                f"A {entity_label} with order_id '{cleaned_order_id}' or "
                f"{txn_id_field} '{cleaned_txn_id}' already exists."
            )
        ) from exc

    logger.info(
        "Created %s id=%s %s='%s' order_id='%s' currency=%s amount=%s status=%s user='%s'.",
        entity_label,
        txn.id,
        txn_id_field,
        cleaned_txn_id,
        cleaned_order_id,
        cleaned_currency,
        f"{txn.amount:.2f}",
        cleaned_status,
        validated_user.username,
    )
    return txn


def create_business_transaction(
    *,
    user,
    business_transaction_id: Any,
    order_id: Any,
    amount: Any,
    currency: Any,
    payment_status: Any,
    transaction_date: Any,
    import_batch: ImportBatch | None = None,
) -> BusinessTransaction:
    """Create a validated BusinessTransaction and its atomic AuditLog entry."""
    return _create_payment_transaction(
        model_class=BusinessTransaction,
        txn_id_field="business_transaction_id",
        expected_source_type=ImportBatch.SourceType.BUSINESS,
        expected_unique_constraints=BUSINESS_UNIQUE_CONSTRAINTS,
        created_action="BUSINESS_TRANSACTION_CREATED",
        duplicate_action="BUSINESS_TRANSACTION_DUPLICATE_REJECTED",
        entity_type="BUSINESS_TRANSACTION",
        entity_label="BusinessTransaction",
        user=user,
        txn_id_value=business_transaction_id,
        order_id=order_id,
        amount=amount,
        currency=currency,
        payment_status=payment_status,
        transaction_date=transaction_date,
        import_batch=import_batch,
    )


def create_gateway_transaction(
    *,
    user,
    gateway_transaction_id: Any,
    order_id: Any,
    amount: Any,
    currency: Any,
    payment_status: Any,
    transaction_date: Any,
    import_batch: ImportBatch | None = None,
) -> GatewayTransaction:
    """Create a validated GatewayTransaction and its atomic AuditLog entry."""
    return _create_payment_transaction(
        model_class=GatewayTransaction,
        txn_id_field="gateway_transaction_id",
        expected_source_type=ImportBatch.SourceType.GATEWAY,
        expected_unique_constraints=GATEWAY_UNIQUE_CONSTRAINTS,
        created_action="GATEWAY_TRANSACTION_CREATED",
        duplicate_action="GATEWAY_TRANSACTION_DUPLICATE_REJECTED",
        entity_type="GATEWAY_TRANSACTION",
        entity_label="GatewayTransaction",
        user=user,
        txn_id_value=gateway_transaction_id,
        order_id=order_id,
        amount=amount,
        currency=currency,
        payment_status=payment_status,
        transaction_date=transaction_date,
        import_batch=import_batch,
    )


def _filter_transactions_queryset(
    *,
    model_class: type[BusinessTransaction] | type[GatewayTransaction],
    txn_id_field: str,
    order_id: str | None = None,
    txn_id_value: str | None = None,
    currency: str | None = None,
    payment_status: str | None = None,
    import_batch_id: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
):
    """Build a filtered, N+1-safe queryset enforcing strict query filter validation."""
    queryset = model_class.objects.select_related("import_batch", "created_by").order_by(
        "-transaction_date", "-id"
    )

    if order_id is not None:
        try:
            cleaned_order_id = validate_transaction_identifier(order_id, field_name="order_id")
        except DjangoValidationError as exc:
            raise _to_drf_validation_error(exc, field_name="order_id") from exc
        queryset = queryset.filter(order_id=cleaned_order_id)

    if txn_id_value is not None:
        try:
            cleaned_txn_id = validate_transaction_identifier(txn_id_value, field_name=txn_id_field)
        except DjangoValidationError as exc:
            raise _to_drf_validation_error(exc, field_name=txn_id_field) from exc
        queryset = queryset.filter(**{txn_id_field: cleaned_txn_id})

    if currency is not None:
        try:
            cleaned_currency = validate_payment_currency(currency)
        except DjangoValidationError as exc:
            raise _to_drf_validation_error(exc, field_name="currency") from exc
        queryset = queryset.filter(currency=cleaned_currency)

    if payment_status is not None:
        try:
            cleaned_status = validate_transaction_status(payment_status)
        except DjangoValidationError as exc:
            raise _to_drf_validation_error(exc, field_name="payment_status") from exc
        queryset = queryset.filter(payment_status=cleaned_status)

    if import_batch_id is not None:
        if isinstance(import_batch_id, bool):
            raise ValidationError(
                {"import_batch": "import_batch must be a positive integer ID."}
            )
        if isinstance(import_batch_id, int):
            if import_batch_id <= 0:
                raise ValidationError(
                    {"import_batch": "import_batch must be a positive integer ID."}
                )
            parsed_batch_id = import_batch_id
        elif isinstance(import_batch_id, str):
            cleaned_batch_param = import_batch_id.strip()
            if not cleaned_batch_param.isdigit() or int(cleaned_batch_param) <= 0:
                raise ValidationError(
                    {"import_batch": "import_batch must be a positive integer ID."}
                )
            parsed_batch_id = int(cleaned_batch_param)
        else:
            raise ValidationError(
                {"import_batch": "import_batch must be a positive integer ID."}
            )
        queryset = queryset.filter(import_batch_id=parsed_batch_id)

    parsed_from = None
    if date_from is not None:
        try:
            parsed_from = validate_payment_datetime(date_from, field_name="date_from")
        except DjangoValidationError as exc:
            raise _to_drf_validation_error(exc, field_name="date_from") from exc

    parsed_to = None
    if date_to is not None:
        try:
            parsed_to = validate_payment_datetime(date_to, field_name="date_to")
        except DjangoValidationError as exc:
            raise _to_drf_validation_error(exc, field_name="date_to") from exc

    if parsed_from is not None and parsed_to is not None and parsed_from > parsed_to:
        raise ValidationError(
            {"date_range": "date_from must be less than or equal to date_to."}
        )

    if parsed_from is not None:
        queryset = queryset.filter(transaction_date__gte=parsed_from)
    if parsed_to is not None:
        queryset = queryset.filter(transaction_date__lte=parsed_to)

    return queryset


def get_business_transactions_queryset(
    *,
    order_id: str | None = None,
    business_transaction_id: str | None = None,
    currency: str | None = None,
    payment_status: str | None = None,
    import_batch_id: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
):
    """Return filtered BusinessTransaction queryset with related objects preloaded."""
    return _filter_transactions_queryset(
        model_class=BusinessTransaction,
        txn_id_field="business_transaction_id",
        order_id=order_id,
        txn_id_value=business_transaction_id,
        currency=currency,
        payment_status=payment_status,
        import_batch_id=import_batch_id,
        date_from=date_from,
        date_to=date_to,
    )


def get_gateway_transactions_queryset(
    *,
    order_id: str | None = None,
    gateway_transaction_id: str | None = None,
    currency: str | None = None,
    payment_status: str | None = None,
    import_batch_id: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
):
    """Return filtered GatewayTransaction queryset with related objects preloaded."""
    return _filter_transactions_queryset(
        model_class=GatewayTransaction,
        txn_id_field="gateway_transaction_id",
        order_id=order_id,
        txn_id_value=gateway_transaction_id,
        currency=currency,
        payment_status=payment_status,
        import_batch_id=import_batch_id,
        date_from=date_from,
        date_to=date_to,
    )


def get_transactions_by_order_id(*, order_id: str | None) -> dict:
    """
    Look up both Business and Gateway transactions for an exact case-sensitive order_id.

    Raises DRF ValidationError (400) if missing/blank, or NotFound (404) if neither exists.
    """
    if order_id is None:
        raise ValidationError({"order_id": "order_id query parameter is required."})

    try:
        cleaned_order_id = validate_transaction_identifier(order_id, field_name="order_id")
    except DjangoValidationError as exc:
        raise _to_drf_validation_error(exc, field_name="order_id") from exc

    business_txn = (
        BusinessTransaction.objects.select_related("import_batch", "created_by")
        .filter(order_id=cleaned_order_id)
        .first()
    )
    gateway_txn = (
        GatewayTransaction.objects.select_related("import_batch", "created_by")
        .filter(order_id=cleaned_order_id)
        .first()
    )

    if business_txn is None and gateway_txn is None:
        raise NotFound(f"No payment transactions found for order_id '{cleaned_order_id}'.")

    return {
        "order_id": cleaned_order_id,
        "has_business_transaction": business_txn is not None,
        "has_gateway_transaction": gateway_txn is not None,
        "business_transaction": business_txn,
        "gateway_transaction": gateway_txn,
    }
