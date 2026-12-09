"""Service layer for Bank Settlement CSV import (two-tier atomic) and read queries."""

import logging
from datetime import date, datetime
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from django.db.models import Count, Sum
from rest_framework import status
from rest_framework.exceptions import APIException, ValidationError

from apps.imports.models import ImportBatch
from apps.imports.services import (
    build_batch_result_summary,
    complete_import_batch,
    fail_import_batch,
    start_import_batch,
)
from apps.imports.validators import (
    CsvValidationError,
    parse_csv_structure,
    validate_csv_upload,
    validate_currency,
    validate_decimal_amount,
    validate_settlement_date,
)
from apps.payments.models import (
    BankSettlement,
    BankSettlementItem,
    GatewayTransaction,
)
from apps.payments.services import (
    BANK_SETTLEMENT_ITEM_UNIQUE_CONSTRAINTS,
    BANK_SETTLEMENT_REF_UNIQUE_CONSTRAINTS,
    is_expected_unique_violation,
)
from apps.payments.validators import (
    MAX_IDENTIFIER_LENGTH,
    validate_payment_currency,
    validate_transaction_identifier,
)
from apps.users.audit_services import record_audit_log
from apps.users.models import User
from apps.users.permissions import IsAdminOrFinanceRole, require_active_user_actor

logger = logging.getLogger(__name__)

_LOOKUP_CHUNK_SIZE = 5000

BANK_CSV_HEADERS = (
    "settlement_reference",
    "settlement_date",
    "currency",
    "gross_amount",
    "fee_amount",
    "refund_amount",
    "adjustment_amount",
    "net_amount",
    "gateway_transaction_id",
    "item_amount",
)


class BankRowValidationError(Exception):
    """Expected row-level validation failure rolled back inside the row savepoint."""

    def __init__(self, message: str) -> None:
        self.message = message
        super().__init__(message)


class _ZeroSuccessfulRowsError(Exception):
    """Internal control signal rolling back outer batch atomic block when 0 rows succeed."""


class _BatchNotProcessingError(Exception):
    """Internal control signal when a batch is no longer PROCESSING upon lock acquisition."""


class StaleImportAbortedError(APIException):
    """HTTP 409 raised when an import resumes after its batch was already marked FAILED or COMPLETED."""

    status_code = status.HTTP_409_CONFLICT
    default_detail = "Import batch is no longer PROCESSING and cannot be imported."
    default_code = "stale_import_aborted"


def _parse_header_values(raw_row: dict[str, str]) -> dict:
    """Validate and parse all 8 BankSettlement header fields plus the net formula."""
    try:
        settlement_reference = validate_transaction_identifier(
            raw_row.get("settlement_reference"),
            field_name="settlement_reference",
        )
        settlement_date = validate_settlement_date(
            raw_row.get("settlement_date"),
            field_name="settlement_date",
        )
        currency = validate_currency(raw_row.get("currency"))
        gross_amount = validate_decimal_amount(
            raw_row.get("gross_amount"),
            field_name="gross_amount",
            allow_zero=False,
            allow_negative=False,
        )
        fee_amount = validate_decimal_amount(
            raw_row.get("fee_amount"),
            field_name="fee_amount",
            allow_zero=True,
            allow_negative=False,
        )
        refund_amount = validate_decimal_amount(
            raw_row.get("refund_amount"),
            field_name="refund_amount",
            allow_zero=True,
            allow_negative=False,
        )
        adjustment_amount = validate_decimal_amount(
            raw_row.get("adjustment_amount"),
            field_name="adjustment_amount",
            allow_zero=True,
            allow_negative=True,
        )
        net_amount = validate_decimal_amount(
            raw_row.get("net_amount"),
            field_name="net_amount",
            allow_zero=True,
            allow_negative=True,
        )
    except (CsvValidationError, DjangoValidationError) as exc:
        msg = exc.message if isinstance(exc, CsvValidationError) else "; ".join(exc.messages)
        raise BankRowValidationError(msg) from exc

    expected_net = gross_amount - fee_amount - refund_amount + adjustment_amount
    if net_amount != expected_net:
        raise BankRowValidationError(
            f"net_amount ({net_amount:.2f}) does not match expected formula "
            f"gross - fee - refund + adjustment ({expected_net:.2f})."
        )

    return {
        "settlement_reference": settlement_reference,
        "settlement_date": settlement_date,
        "currency": currency,
        "gross_amount": gross_amount,
        "fee_amount": fee_amount,
        "refund_amount": refund_amount,
        "adjustment_amount": adjustment_amount,
        "net_amount": net_amount,
    }


def _header_matches_existing(settlement: BankSettlement, parsed_header: dict) -> bool:
    """Verify sibling CSV rows with the same settlement_reference carry identical headers."""
    return (
        settlement.settlement_date == parsed_header["settlement_date"]
        and settlement.currency == parsed_header["currency"]
        and settlement.gross_amount == parsed_header["gross_amount"]
        and settlement.fee_amount == parsed_header["fee_amount"]
        and settlement.refund_amount == parsed_header["refund_amount"]
        and settlement.adjustment_amount == parsed_header["adjustment_amount"]
        and settlement.net_amount == parsed_header["net_amount"]
    )


def _format_django_validation_error(exc: DjangoValidationError) -> str:
    """Flatten a Django ValidationError into a concise, safe row-error message."""
    if hasattr(exc, "message_dict"):
        messages: list[str] = []
        for val in exc.message_dict.values():
            if isinstance(val, list):
                messages.extend(str(item) for item in val)
            else:
                messages.append(str(val))
        return "; ".join(messages) or "Row validation failed."
    return "; ".join(str(msg) for msg in exc.messages) or "Row validation failed."


def _fetch_gateway_transactions_by_id(
    candidates: set[str],
) -> dict[str, GatewayTransaction]:
    """Preload existing GatewayTransaction rows in bounded chunks of candidate IDs."""
    if not candidates:
        return {}
    existing: dict[str, GatewayTransaction] = {}
    candidate_list = list(candidates)
    for start in range(0, len(candidate_list), _LOOKUP_CHUNK_SIZE):
        chunk = candidate_list[start : start + _LOOKUP_CHUNK_SIZE]
        for gw_txn in GatewayTransaction.objects.filter(gateway_transaction_id__in=chunk):
            existing[gw_txn.gateway_transaction_id] = gw_txn
    return existing


def _fetch_bank_settlements_by_ref(
    candidates: set[str],
) -> dict[str, BankSettlement]:
    """Preload existing BankSettlement rows in bounded chunks of candidate references."""
    if not candidates:
        return {}
    existing: dict[str, BankSettlement] = {}
    candidate_list = list(candidates)
    for start in range(0, len(candidate_list), _LOOKUP_CHUNK_SIZE):
        chunk = candidate_list[start : start + _LOOKUP_CHUNK_SIZE]
        for settlement in BankSettlement.objects.filter(settlement_reference__in=chunk):
            existing[settlement.settlement_reference] = settlement
    return existing


def _process_settlement_row(
    *,
    row_number: int,
    raw_row: dict[str, str] | None,
    batch: ImportBatch,
    user,
    gateway_txns_by_id: dict[str, GatewayTransaction],
    settlement_cache: dict[str, BankSettlement],
    seen_settlement_gw_pairs: set[tuple[str, int]],
    conflicted_settlement_refs: set[str],
) -> bool:
    """
    Validate one CSV row and atomically persist header (if needed) + BankSettlementItem.

    Validates all header and item fields AND resolves preloaded GatewayTransaction BEFORE
    creating any BankSettlement so an invalid item never leaves an orphan header. Updates
    `settlement_cache` and `seen_settlement_gw_pairs` only after both DB persistence and
    AuditLog creation succeed inside the active savepoint.
    Returns True if a new BankSettlement header was created, False if reused.
    """
    if raw_row is None:
        raise BankRowValidationError("Row is empty.")
    if "__row_error__" in raw_row:
        raise BankRowValidationError(raw_row["__row_error__"])

    parsed_header = _parse_header_values(raw_row)
    settlement_ref = parsed_header["settlement_reference"]

    try:
        gateway_txn_id = validate_transaction_identifier(
            raw_row.get("gateway_transaction_id"),
            field_name="gateway_transaction_id",
        )
        item_amount = validate_decimal_amount(
            raw_row.get("item_amount"),
            field_name="item_amount",
            allow_zero=False,
            allow_negative=False,
        )
    except (CsvValidationError, DjangoValidationError) as exc:
        msg = exc.message if isinstance(exc, CsvValidationError) else "; ".join(exc.messages)
        raise BankRowValidationError(msg) from exc

    gateway_txn = gateway_txns_by_id.get(gateway_txn_id)
    if gateway_txn is None:
        raise BankRowValidationError(
            f"Unknown gateway_transaction_id '{gateway_txn_id}'."
        )

    if settlement_ref in conflicted_settlement_refs:
        raise BankRowValidationError(
            f"Settlement reference '{settlement_ref}' was already imported "
            "and cannot be overwritten."
        )

    existing_settlement = settlement_cache.get(settlement_ref)

    if existing_settlement is not None:
        if existing_settlement.import_batch_id != batch.id:
            raise BankRowValidationError(
                f"Settlement reference '{settlement_ref}' was already imported in batch "
                f"#{existing_settlement.import_batch_id} and cannot be overwritten."
            )
        if not _header_matches_existing(existing_settlement, parsed_header):
            raise BankRowValidationError(
                f"Settlement header values for '{settlement_ref}' do not match earlier rows in this file."
            )
        if (settlement_ref, gateway_txn.id) in seen_settlement_gw_pairs:
            raise BankRowValidationError(
                f"Duplicate gateway_transaction_id '{gateway_txn_id}' within settlement '{settlement_ref}'."
            )
        settlement = existing_settlement
        created_header = False
    else:
        settlement = BankSettlement(
            **parsed_header,
            import_batch=batch,
            created_by=user,
        )
        try:
            settlement.full_clean_for_import()
        except DjangoValidationError as exc:
            raise BankRowValidationError(_format_django_validation_error(exc)) from exc
        settlement.save()
        record_audit_log(
            user=user,
            action="BANK_SETTLEMENT_CREATED",
            entity_type="BANK_SETTLEMENT",
            entity_id=settlement.id,
            description=(
                f"Created BankSettlement '{settlement.settlement_reference}' "
                f"({settlement.currency} gross={settlement.gross_amount:.2f}, "
                f"net={settlement.net_amount:.2f}) in batch #{batch.id}."
            ),
            metadata={
                "settlement_reference": settlement.settlement_reference,
                "settlement_date": settlement.settlement_date.isoformat(),
                "currency": settlement.currency,
                "gross_amount": f"{settlement.gross_amount:.2f}",
                "net_amount": f"{settlement.net_amount:.2f}",
                "import_batch_id": batch.id,
            },
        )
        created_header = True

    item = BankSettlementItem(
        settlement=settlement,
        gateway_transaction=gateway_txn,
        item_amount=item_amount,
        row_number=row_number,
    )
    try:
        item.full_clean_for_import()
    except DjangoValidationError as exc:
        raise BankRowValidationError(_format_django_validation_error(exc)) from exc
    item.save()

    settlement_cache[settlement_ref] = settlement
    seen_settlement_gw_pairs.add((settlement_ref, gateway_txn.id))
    return created_header


def import_bank_settlements_csv(*, user, uploaded_file) -> dict:
    """
    Validate and ingest a Bank Settlement CSV using the Two-Tier Atomic Batch Strategy.

    Locks the ImportBatch row FOR UPDATE for the duration of the outer transaction so
    concurrent stale-batch recovery cannot interfere, rolls back only invalid rows in
    inner savepoints, prevents orphan headers, and rolls back the whole batch on
    unexpected database or AuditLog failures.
    """
    validated_user = require_active_user_actor(
        user,
        allowed_roles=(User.Role.ADMIN, User.Role.FINANCE),
        message=IsAdminOrFinanceRole.message,
    )

    try:
        safe_file_name, file_hash, decoded_text = validate_csv_upload(uploaded_file)
    except CsvValidationError as exc:
        raise ValidationError({"file": exc.message}) from exc

    batch = start_import_batch(
        user=validated_user,
        source_type=ImportBatch.SourceType.BANK,
        file_name=safe_file_name,
        file_hash=file_hash,
    )

    try:
        parsed_rows = parse_csv_structure(decoded_text, BANK_CSV_HEADERS)
    except CsvValidationError as exc:
        with transaction.atomic():
            locked_batch = ImportBatch.objects.select_for_update().get(pk=batch.pk)
            if locked_batch.import_status != ImportBatch.ImportStatus.PROCESSING:
                logger.warning(
                    "Aborted structural-failure update for batch_id=%s because status became '%s'.",
                    locked_batch.id,
                    locked_batch.import_status,
                )
                raise StaleImportAbortedError(
                    detail=(
                        f"Import batch #{locked_batch.id} has status '{locked_batch.import_status}' "
                        "and cannot be processed."
                    )
                ) from exc
            fail_import_batch(batch=locked_batch, reason=exc.message, user=validated_user)
        raise ValidationError({"file": exc.message, "batch_id": batch.id}) from exc

    candidate_gw_txn_ids: set[str] = set()
    candidate_settlement_refs: set[str] = set()
    for _, raw_row in parsed_rows:
        if raw_row is None or "__row_error__" in raw_row:
            continue
        raw_gw = (raw_row.get("gateway_transaction_id") or "").strip()
        raw_stl = (raw_row.get("settlement_reference") or "").strip()
        if raw_gw and len(raw_gw) <= MAX_IDENTIFIER_LENGTH:
            candidate_gw_txn_ids.add(raw_gw)
        if raw_stl and len(raw_stl) <= MAX_IDENTIFIER_LENGTH:
            candidate_settlement_refs.add(raw_stl)

    row_errors: list[dict] = []
    successful_records = 0
    failed_records = 0
    settlements_created = 0
    settlement_cache: dict[str, BankSettlement] = {}
    seen_settlement_gw_pairs: set[tuple[str, int]] = set()
    conflicted_settlement_refs: set[str] = set()

    try:
        with transaction.atomic():
            batch = ImportBatch.objects.select_for_update().get(pk=batch.pk)
            if batch.import_status != ImportBatch.ImportStatus.PROCESSING:
                raise _BatchNotProcessingError(batch.import_status)

            gateway_txns_by_id = _fetch_gateway_transactions_by_id(candidate_gw_txn_ids)
            settlement_cache.update(_fetch_bank_settlements_by_ref(candidate_settlement_refs))

            for row_number, raw_row in parsed_rows:
                try:
                    with transaction.atomic():
                        created_header = _process_settlement_row(
                            row_number=row_number,
                            raw_row=raw_row,
                            batch=batch,
                            user=validated_user,
                            gateway_txns_by_id=gateway_txns_by_id,
                            settlement_cache=settlement_cache,
                            seen_settlement_gw_pairs=seen_settlement_gw_pairs,
                            conflicted_settlement_refs=conflicted_settlement_refs,
                        )
                        successful_records += 1
                        if created_header:
                            settlements_created += 1
                except BankRowValidationError as exc:
                    failed_records += 1
                    if len(row_errors) < settings.MAX_IMPORT_ERROR_DETAILS:
                        row_errors.append({"row": row_number, "error": exc.message})
                except IntegrityError as exc:
                    if is_expected_unique_violation(
                        exc,
                        expected_constraints=BANK_SETTLEMENT_REF_UNIQUE_CONSTRAINTS,
                    ):
                        failed_records += 1
                        conflicted_ref = (
                            (raw_row.get("settlement_reference") or "").strip()
                            if isinstance(raw_row, dict)
                            else ""
                        )
                        if conflicted_ref:
                            conflicted_settlement_refs.add(conflicted_ref)
                        if len(row_errors) < settings.MAX_IMPORT_ERROR_DETAILS:
                            row_errors.append(
                                {
                                    "row": row_number,
                                    "error": (
                                        f"Settlement reference '{conflicted_ref}' was already "
                                        "imported and cannot be overwritten."
                                    )
                                    if conflicted_ref
                                    else "Settlement reference already exists and cannot be overwritten.",
                                }
                            )
                    elif is_expected_unique_violation(
                        exc,
                        expected_constraints=BANK_SETTLEMENT_ITEM_UNIQUE_CONSTRAINTS,
                    ):
                        failed_records += 1
                        if len(row_errors) < settings.MAX_IMPORT_ERROR_DETAILS:
                            row_errors.append(
                                {
                                    "row": row_number,
                                    "error": "Duplicate gateway transaction for this settlement already exists.",
                                }
                            )
                    else:
                        raise

            total_records = successful_records + failed_records
            if successful_records == 0:
                raise _ZeroSuccessfulRowsError()

            complete_import_batch(
                batch=batch,
                total_records=total_records,
                successful_records=successful_records,
                failed_records=failed_records,
                user=validated_user,
            )
            record_audit_log(
                user=validated_user,
                action="BANK_SETTLEMENT_IMPORTED",
                entity_type="IMPORT_BATCH",
                entity_id=batch.id,
                description=(
                    f"Imported bank settlement batch #{batch.id}: "
                    f"{settlements_created} settlement(s), {successful_records} item(s) succeeded, "
                    f"{failed_records} row(s) failed."
                ),
                metadata={
                    "batch_id": batch.id,
                    "settlements_created": settlements_created,
                    "items_created": successful_records,
                    "failed_records": failed_records,
                },
            )
    except _BatchNotProcessingError as exc:
        current_status = exc.args[0] if exc.args else "UNKNOWN"
        logger.warning(
            "Aborted bank settlement import for batch_id=%s because status became '%s'.",
            batch.id,
            current_status,
        )
        raise StaleImportAbortedError(
            detail=(
                f"Import batch #{batch.id} has status '{current_status}' "
                "and cannot be processed."
            )
        ) from exc
    except _ZeroSuccessfulRowsError:
        total_records = successful_records + failed_records
        failed_batch = fail_import_batch(
            batch=batch,
            reason="All data rows failed validation; zero settlement items were imported.",
            user=validated_user,
            total_records=total_records,
            failed_records=failed_records,
        )
        summary = build_batch_result_summary(failed_batch)
        summary["settlements_created"] = 0
        summary["errors"] = row_errors
        return summary
    except Exception:
        logger.exception(
            "Unexpected error during bank settlement import batch_id=%s source_type=BANK file_hash=%s.",
            batch.id,
            batch.file_hash,
        )
        try:
            with transaction.atomic():
                locked_batch = ImportBatch.objects.select_for_update().get(pk=batch.pk)
                if locked_batch.import_status == ImportBatch.ImportStatus.PROCESSING:
                    fail_import_batch(
                        batch=locked_batch,
                        reason="Unexpected system or database error during bank settlement import.",
                        user=validated_user,
                        total_records=0,
                        failed_records=0,
                    )
        except Exception:
            logger.exception(
                "Could not mark batch_id=%s (file_hash=%s) as FAILED after rollback; "
                "manual Admin stale-batch recovery required.",
                batch.id,
                batch.file_hash,
            )
        raise

    summary = build_batch_result_summary(batch)
    summary["settlements_created"] = settlements_created
    summary["errors"] = row_errors
    return summary


def _parse_filter_date(raw_value: str, *, field_name: str) -> date:
    """Validate strict YYYY-MM-DD query filter dates for settlement endpoints."""
    try:
        return validate_settlement_date(raw_value, field_name=field_name)
    except CsvValidationError as exc:
        raise ValidationError({field_name: exc.message}) from exc


def _parse_filter_currency(raw_value: str) -> str:
    """Validate currency query filters without silent case conversion."""
    try:
        return validate_payment_currency(raw_value)
    except DjangoValidationError as exc:
        raise ValidationError({"currency": exc.messages}) from exc


def _parse_positive_int_filter(raw_value: str, *, field_name: str) -> int:
    """Validate positive integer ID filters cleanly."""
    cleaned = raw_value.strip()
    if not cleaned.isdigit() or int(cleaned) <= 0:
        raise ValidationError({field_name: f"{field_name} must be a positive integer ID."})
    return int(cleaned)


def get_bank_settlements_queryset(
    *,
    settlement_reference: str | None = None,
    currency: str | None = None,
    settlement_date: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    import_batch_id: str | None = None,
):
    """Return filtered BankSettlement queryset with item_count and relations preloaded."""
    queryset = (
        BankSettlement.objects.select_related("import_batch", "created_by")
        .annotate(
            item_count=Count("items"),
            computed_items_total=Sum("items__item_amount"),
        )
        .order_by("-settlement_date", "-id")
    )

    if settlement_reference is not None:
        try:
            cleaned_ref = validate_transaction_identifier(
                settlement_reference,
                field_name="settlement_reference",
            )
        except DjangoValidationError as exc:
            raise ValidationError({"settlement_reference": exc.messages}) from exc
        queryset = queryset.filter(settlement_reference=cleaned_ref)

    if currency is not None:
        queryset = queryset.filter(currency=_parse_filter_currency(currency))

    if settlement_date is not None:
        queryset = queryset.filter(
            settlement_date=_parse_filter_date(settlement_date, field_name="settlement_date")
        )

    parsed_from = (
        _parse_filter_date(date_from, field_name="date_from")
        if date_from is not None
        else None
    )
    parsed_to = (
        _parse_filter_date(date_to, field_name="date_to")
        if date_to is not None
        else None
    )
    if parsed_from is not None and parsed_to is not None and parsed_from > parsed_to:
        raise ValidationError({"date_range": "date_from must be less than or equal to date_to."})
    if parsed_from is not None:
        queryset = queryset.filter(settlement_date__gte=parsed_from)
    if parsed_to is not None:
        queryset = queryset.filter(settlement_date__lte=parsed_to)

    if import_batch_id is not None:
        queryset = queryset.filter(
            import_batch_id=_parse_positive_int_filter(
                import_batch_id,
                field_name="import_batch",
            )
        )

    return queryset


def get_bank_settlement_items_queryset(
    *,
    settlement_reference: str | None = None,
    gateway_transaction_id: str | None = None,
    currency: str | None = None,
    settlement_date: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    import_batch_id: str | None = None,
):
    """Return filtered BankSettlementItem queryset deriving batch/creator via settlement."""
    queryset = BankSettlementItem.objects.select_related(
        "settlement",
        "settlement__import_batch",
        "settlement__created_by",
        "gateway_transaction",
    ).order_by("settlement_id", "row_number", "id")

    if settlement_reference is not None:
        try:
            cleaned_ref = validate_transaction_identifier(
                settlement_reference,
                field_name="settlement_reference",
            )
        except DjangoValidationError as exc:
            raise ValidationError({"settlement_reference": exc.messages}) from exc
        queryset = queryset.filter(settlement__settlement_reference=cleaned_ref)

    if gateway_transaction_id is not None:
        try:
            cleaned_gw_id = validate_transaction_identifier(
                gateway_transaction_id,
                field_name="gateway_transaction_id",
            )
        except DjangoValidationError as exc:
            raise ValidationError({"gateway_transaction_id": exc.messages}) from exc
        queryset = queryset.filter(gateway_transaction__gateway_transaction_id=cleaned_gw_id)

    if currency is not None:
        queryset = queryset.filter(settlement__currency=_parse_filter_currency(currency))

    if settlement_date is not None:
        queryset = queryset.filter(
            settlement__settlement_date=_parse_filter_date(
                settlement_date,
                field_name="settlement_date",
            )
        )

    parsed_from = (
        _parse_filter_date(date_from, field_name="date_from")
        if date_from is not None
        else None
    )
    parsed_to = (
        _parse_filter_date(date_to, field_name="date_to")
        if date_to is not None
        else None
    )
    if parsed_from is not None and parsed_to is not None and parsed_from > parsed_to:
        raise ValidationError({"date_range": "date_from must be less than or equal to date_to."})
    if parsed_from is not None:
        queryset = queryset.filter(settlement__settlement_date__gte=parsed_from)
    if parsed_to is not None:
        queryset = queryset.filter(settlement__settlement_date__lte=parsed_to)

    if import_batch_id is not None:
        queryset = queryset.filter(
            settlement__import_batch_id=_parse_positive_int_filter(
                import_batch_id,
                field_name="import_batch",
            )
        )

    return queryset
