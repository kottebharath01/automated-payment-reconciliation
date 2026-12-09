"""Shared service engine for payment transaction (Business & Gateway) CSV imports."""

import logging
from collections.abc import Callable
from typing import Any

from django.conf import settings
from django.db import IntegrityError, transaction
from rest_framework.exceptions import ValidationError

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
)
from apps.payments.models import BusinessTransaction, GatewayTransaction
from apps.payments.services import (
    is_expected_unique_violation,
    persist_payment_transaction_record,
    validate_payment_transaction_fields,
)
from apps.payments.settlement_services import StaleImportAbortedError
from apps.payments.validators import MAX_IDENTIFIER_LENGTH
from apps.users.audit_services import record_audit_log
from apps.users.models import User
from apps.users.permissions import IsAdminOrFinanceRole, require_active_user_actor

logger = logging.getLogger(__name__)

_DUPLICATE_LOOKUP_CHUNK_SIZE = 5000


class _TransactionRowValidationError(Exception):
    """Expected row-level validation failure rolled back inside the row savepoint."""

    def __init__(self, message: str) -> None:
        self.message = message
        super().__init__(message)


class _ZeroSuccessfulRowsError(Exception):
    """Internal signal rolling back outer batch atomic block when 0 rows succeed."""


class _BatchNotProcessingError(Exception):
    """Internal signal when an ImportBatch is no longer PROCESSING upon lock acquisition."""


def _extract_validation_error_message(exc: ValidationError) -> str:
    """Flatten a structured DRF ValidationError into a single safe row-error string."""
    detail = exc.detail
    messages: list[str] = []
    if isinstance(detail, dict):
        for val in detail.values():
            if isinstance(val, list):
                messages.extend(str(item) for item in val)
            else:
                messages.append(str(val))
    elif isinstance(detail, list):
        messages.extend(str(item) for item in detail)
    else:
        messages.append(str(detail))
    return "; ".join(messages) or "Row validation failed."


def fetch_existing_transaction_values(
    *,
    model_class: type[BusinessTransaction] | type[GatewayTransaction],
    field_name: str,
    candidates: set[str],
) -> set[str]:
    """Fetch existing database identifiers in bounded chunks to avoid per-row precheck queries."""
    if not candidates:
        return set()
    existing: set[str] = set()
    candidate_list = list(candidates)
    for start in range(0, len(candidate_list), _DUPLICATE_LOOKUP_CHUNK_SIZE):
        chunk = candidate_list[start : start + _DUPLICATE_LOOKUP_CHUNK_SIZE]
        existing.update(
            model_class.objects.filter(**{f"{field_name}__in": chunk}).values_list(
                field_name,
                flat=True,
            )
        )
    return existing


def _process_transaction_row(
    *,
    raw_row: dict[str, str] | None,
    batch: ImportBatch,
    user,
    model_class: type[BusinessTransaction] | type[GatewayTransaction],
    txn_id_field: str,
    created_action: str,
    entity_type: str,
    entity_label: str,
    existing_order_ids: set[str],
    existing_txn_ids: set[str],
    seen_order_ids: set[str],
    seen_txn_ids: set[str],
) -> tuple[str, str]:
    """
    Validate one CSV row, enforce duplicate checks, persist transaction record, and audit.

    Must execute inside a per-row `transaction.atomic()` savepoint so validation errors or
    expected unique conflicts roll back cleanly without disturbing earlier committed rows.
    """
    if raw_row is None:
        raise _TransactionRowValidationError("Row is empty.")
    if "__row_error__" in raw_row:
        raise _TransactionRowValidationError(raw_row["__row_error__"])

    try:
        cleaned_fields = validate_payment_transaction_fields(
            txn_id_field=txn_id_field,
            txn_id_value=raw_row.get(txn_id_field),
            order_id=raw_row.get("order_id"),
            amount=raw_row.get("amount"),
            currency=raw_row.get("currency"),
            payment_status=raw_row.get("payment_status"),
            transaction_date=raw_row.get("transaction_date"),
        )
    except ValidationError as exc:
        raise _TransactionRowValidationError(_extract_validation_error_message(exc)) from exc

    cleaned_order_id = cleaned_fields["order_id"]
    cleaned_txn_id = cleaned_fields[txn_id_field]

    if cleaned_order_id in seen_order_ids or cleaned_order_id in existing_order_ids:
        raise _TransactionRowValidationError(f"Duplicate order_id '{cleaned_order_id}'.")

    if cleaned_txn_id in seen_txn_ids or cleaned_txn_id in existing_txn_ids:
        raise _TransactionRowValidationError(
            f"Duplicate {txn_id_field} '{cleaned_txn_id}'."
        )

    persist_payment_transaction_record(
        model_class=model_class,
        txn_id_field=txn_id_field,
        created_action=created_action,
        entity_type=entity_type,
        entity_label=entity_label,
        user=user,
        cleaned_fields=cleaned_fields,
        import_batch=batch,
        allow_processing_batch=True,
    )
    return cleaned_order_id, cleaned_txn_id


def import_payment_transactions_csv(
    *,
    user,
    uploaded_file,
    model_class: type[BusinessTransaction] | type[GatewayTransaction],
    source_type: str,
    csv_headers: tuple[str, ...],
    txn_id_field: str,
    unique_constraints: frozenset[str],
    created_action: str,
    batch_imported_action: str,
    entity_type: str,
    entity_label: str,
    resource_label: str,
    fetch_existing_fn: Callable[..., set[str]] | None = None,
) -> dict[str, Any]:
    """
    Validate and ingest a Business or Gateway Transactions CSV using Two-Tier Atomicity.

    Locks the ImportBatch row FOR UPDATE during batch processing, wraps each row in a
    savepoint so invalid/duplicate rows roll back individually, preloads candidate duplicate IDs
    in bulk to avoid per-row precheck queries while keeping DB UniqueConstraints authoritative,
    and rolls back all rows on unexpected batch/audit errors.
    """
    validated_user = require_active_user_actor(
        user,
        allowed_roles=(User.Role.ADMIN, User.Role.FINANCE),
        message=IsAdminOrFinanceRole.message,
    )

    if fetch_existing_fn is None:
        def _default_fetch_existing(*, field_name: str, candidates: set[str]) -> set[str]:
            return fetch_existing_transaction_values(
                model_class=model_class,
                field_name=field_name,
                candidates=candidates,
            )

        fetch_existing_fn = _default_fetch_existing

    try:
        safe_file_name, file_hash, decoded_text = validate_csv_upload(uploaded_file)
    except CsvValidationError as exc:
        raise ValidationError({"file": exc.message}) from exc

    batch = start_import_batch(
        user=validated_user,
        source_type=source_type,
        file_name=safe_file_name,
        file_hash=file_hash,
    )

    try:
        parsed_rows = parse_csv_structure(decoded_text, csv_headers)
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
                        f"Import batch #{locked_batch.id} has status "
                        f"'{locked_batch.import_status}' and cannot be processed."
                    )
                ) from exc
            fail_import_batch(batch=locked_batch, reason=exc.message, user=validated_user)
        raise ValidationError({"file": exc.message, "batch_id": batch.id}) from exc

    candidate_order_ids: set[str] = set()
    candidate_txn_ids: set[str] = set()
    for _, raw_row in parsed_rows:
        if raw_row is None or "__row_error__" in raw_row:
            continue
        raw_order = (raw_row.get("order_id") or "").strip()
        raw_txn = (raw_row.get(txn_id_field) or "").strip()
        if raw_order and len(raw_order) <= MAX_IDENTIFIER_LENGTH:
            candidate_order_ids.add(raw_order)
        if raw_txn and len(raw_txn) <= MAX_IDENTIFIER_LENGTH:
            candidate_txn_ids.add(raw_txn)

    row_errors: list[dict[str, Any]] = []
    successful_records = 0
    failed_records = 0
    seen_order_ids: set[str] = set()
    seen_txn_ids: set[str] = set()

    try:
        with transaction.atomic():
            batch = ImportBatch.objects.select_for_update().get(pk=batch.pk)
            if batch.import_status != ImportBatch.ImportStatus.PROCESSING:
                raise _BatchNotProcessingError(batch.import_status)

            existing_order_ids = fetch_existing_fn(
                field_name="order_id",
                candidates=candidate_order_ids,
            )
            existing_txn_ids = fetch_existing_fn(
                field_name=txn_id_field,
                candidates=candidate_txn_ids,
            )

            for row_number, raw_row in parsed_rows:
                try:
                    with transaction.atomic():
                        saved_order_id, saved_txn_id = _process_transaction_row(
                            raw_row=raw_row,
                            batch=batch,
                            user=validated_user,
                            model_class=model_class,
                            txn_id_field=txn_id_field,
                            created_action=created_action,
                            entity_type=entity_type,
                            entity_label=entity_label,
                            existing_order_ids=existing_order_ids,
                            existing_txn_ids=existing_txn_ids,
                            seen_order_ids=seen_order_ids,
                            seen_txn_ids=seen_txn_ids,
                        )
                    seen_order_ids.add(saved_order_id)
                    seen_txn_ids.add(saved_txn_id)
                    successful_records += 1
                except _TransactionRowValidationError as exc:
                    failed_records += 1
                    if len(row_errors) < settings.MAX_IMPORT_ERROR_DETAILS:
                        row_errors.append({"row": row_number, "error": exc.message})
                except IntegrityError as exc:
                    if not is_expected_unique_violation(
                        exc,
                        expected_constraints=unique_constraints,
                    ):
                        raise
                    failed_records += 1
                    if len(row_errors) < settings.MAX_IMPORT_ERROR_DETAILS:
                        row_errors.append(
                            {
                                "row": row_number,
                                "error": f"Duplicate order_id or {txn_id_field} already exists.",
                            }
                        )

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
                action=batch_imported_action,
                entity_type="IMPORT_BATCH",
                entity_id=batch.id,
                description=(
                    f"Imported {resource_label} batch #{batch.id}: "
                    f"{successful_records} transaction(s) succeeded, "
                    f"{failed_records} row(s) failed."
                ),
                metadata={
                    "batch_id": batch.id,
                    "transactions_created": successful_records,
                    "failed_records": failed_records,
                },
            )
    except _BatchNotProcessingError as exc:
        current_status = exc.args[0] if exc.args else "UNKNOWN"
        logger.warning(
            "Aborted %s import for batch_id=%s because status became '%s'.",
            resource_label,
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
            reason=f"All data rows failed validation; zero {resource_label}s were imported.",
            user=validated_user,
            total_records=total_records,
            failed_records=failed_records,
        )
        summary = build_batch_result_summary(failed_batch)
        summary["transactions_created"] = 0
        summary["errors"] = row_errors
        return summary
    except Exception:
        logger.exception(
            "Unexpected error during %s import batch_id=%s source_type=%s file_hash=%s.",
            resource_label,
            batch.id,
            source_type,
            batch.file_hash,
        )
        try:
            with transaction.atomic():
                locked_batch = ImportBatch.objects.select_for_update().get(pk=batch.pk)
                if locked_batch.import_status == ImportBatch.ImportStatus.PROCESSING:
                    fail_import_batch(
                        batch=locked_batch,
                        reason=(
                            f"Unexpected system or database error during "
                            f"{resource_label} import."
                        ),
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
    summary["transactions_created"] = successful_records
    summary["errors"] = row_errors
    return summary
