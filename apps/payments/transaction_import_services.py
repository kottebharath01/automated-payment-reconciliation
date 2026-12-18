"""Shared service engine for payment transaction (Business & Gateway) CSV imports."""

import io
import itertools
import logging
from collections.abc import Callable, Iterator
from typing import Any

from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from rest_framework.exceptions import ValidationError

from apps.imports.error_classification import ZeroSuccessfulRowsImportError
from apps.imports.lease_services import (
    configure_worker_financial_timeouts,
    finalize_worker_import_batch_and_job,
)
from apps.imports.models import ImportBatch, ImportJob
from apps.imports.services import (
    build_batch_result_summary,
    complete_import_batch,
    fail_import_batch,
    start_import_batch,
)
from apps.imports.validators import (
    CsvValidationError,
    iter_csv_structure,
    validate_csv_upload_stream,
)
from apps.payments.models import BusinessTransaction, GatewayTransaction
from apps.payments.services import (
    build_payment_created_audit_entry,
    is_expected_unique_violation,
    persist_payment_transaction_record,
    validate_payment_transaction_fields,
)
from apps.payments.settlement_services import StaleImportAbortedError
from apps.payments.validators import MAX_IDENTIFIER_LENGTH
from apps.users.audit_services import record_audit_log, record_audit_logs_bulk
from apps.users.models import User
from apps.users.permissions import IsAdminOrFinanceRole, require_active_user_actor

logger = logging.getLogger(__name__)

_DUPLICATE_LOOKUP_CHUNK_SIZE = 5000
CSV_PARSE_CHUNK_SIZE = 5000
PAYMENT_IMPORT_BULK_CHUNK_SIZE = 1000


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


def _iter_parse_chunks(
    rows_iter: Iterator[tuple[int, dict[str, str] | None]],
    parse_chunk_size: int,
) -> Iterator[list[tuple[int, dict[str, str] | None]]]:
    """Yield bounded parse chunks of at most `parse_chunk_size` lazy CSV rows."""
    bounded_size = max(1, int(parse_chunk_size))
    while True:
        chunk = list(itertools.islice(rows_iter, bounded_size))
        if not chunk:
            break
        yield chunk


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


def _prepare_transaction_row_candidate(
    *,
    raw_row: dict[str, str] | None,
    batch: ImportBatch,
    user,
    model_class: type[BusinessTransaction] | type[GatewayTransaction],
    txn_id_field: str,
    existing_order_ids: set[str],
    existing_txn_ids: set[str],
    seen_order_ids: set[str],
    seen_txn_ids: set[str],
    chunk_seen_order_ids: set[str] | None = None,
    chunk_seen_txn_ids: set[str] | None = None,
) -> tuple[Any, dict[str, Any]]:
    """
    Validate one CSV row without executing DB writes and return an unsaved model instance.

    Checks structural errors, domain field rules, duplicate identifiers across prior/current
    batches and the active chunk, and `full_clean_for_processing_batch()` invariants.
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

    if (
        cleaned_order_id in seen_order_ids
        or (chunk_seen_order_ids is not None and cleaned_order_id in chunk_seen_order_ids)
        or cleaned_order_id in existing_order_ids
    ):
        raise _TransactionRowValidationError(f"Duplicate order_id '{cleaned_order_id}'.")

    if (
        cleaned_txn_id in seen_txn_ids
        or (chunk_seen_txn_ids is not None and cleaned_txn_id in chunk_seen_txn_ids)
        or cleaned_txn_id in existing_txn_ids
    ):
        raise _TransactionRowValidationError(
            f"Duplicate {txn_id_field} '{cleaned_txn_id}'."
        )

    txn = model_class(
        **cleaned_fields,
        import_batch=batch,
        created_by=user,
    )
    try:
        txn.full_clean_for_processing_batch()
    except DjangoValidationError as exc:
        raise _TransactionRowValidationError(
            _extract_validation_error_message(ValidationError(exc.message_dict))
            if hasattr(exc, "message_dict")
            else "; ".join(exc.messages)
        ) from exc

    return txn, cleaned_fields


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
    _, cleaned_fields = _prepare_transaction_row_candidate(
        raw_row=raw_row,
        batch=batch,
        user=user,
        model_class=model_class,
        txn_id_field=txn_id_field,
        existing_order_ids=existing_order_ids,
        existing_txn_ids=existing_txn_ids,
        seen_order_ids=seen_order_ids,
        seen_txn_ids=seen_txn_ids,
    )
    cleaned_order_id = cleaned_fields["order_id"]
    cleaned_txn_id = cleaned_fields[txn_id_field]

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
    existing_batch: ImportBatch | None = None,
    worker_mode: bool = False,
    execution_token=None,
    progress_guard=None,
    statement_timeout_ms: int | None = None,
    idle_in_transaction_timeout_ms: int | None = None,
    staged_file_size: int | None = None,
) -> dict[str, Any]:
    """
    Validate and stream-ingest a Business or Gateway Transactions CSV using Two-Tier Atomicity.

    Validates the upload stream incrementally, lazily iterates CSV rows in bounded parse
    chunks (`CSV_PARSE_CHUNK_SIZE`), preloads DB duplicates per parse chunk inside the outer
    transaction (seeing rows inserted by prior parse chunks), flushes valid rows and bulk
    AuditLog records in bounded chunks (`PAYMENT_IMPORT_BULK_CHUNK_SIZE`) inside chunk
    savepoints before clearing parse-chunk duplicate state, and rolls back on unexpected errors.
    When `worker_mode=True`, runs inside an existing claimed PROCESSING batch, honors
    transaction-local timeouts and lease checkpoints, finalizes ImportJob atomically inside
    transaction C, and propagates errors intact for retry/failure orchestration.
    """
    validated_user = require_active_user_actor(
        user,
        allowed_roles=(User.Role.ADMIN, User.Role.FINANCE),
        message=IsAdminOrFinanceRole.message,
    )

    if worker_mode and existing_batch is None:
        raise ValueError("worker_mode=True requires existing_batch.")

    if fetch_existing_fn is None:
        def _default_fetch_existing(*, field_name: str, candidates: set[str]) -> set[str]:
            return fetch_existing_transaction_values(
                model_class=model_class,
                field_name=field_name,
                candidates=candidates,
            )

        fetch_existing_fn = _default_fetch_existing

    try:
        safe_file_name, file_hash, binary_stream = validate_csv_upload_stream(uploaded_file)
    except CsvValidationError as exc:
        if worker_mode:
            raise
        raise ValidationError({"file": exc.message}) from exc

    is_spooled_stream = binary_stream is not uploaded_file
    text_stream: io.TextIOWrapper | None = None
    row_errors: list[dict[str, Any]] = []
    successful_records = 0
    failed_records = 0
    rows_scanned = 0
    parse_chunk_size = max(1, int(CSV_PARSE_CHUNK_SIZE))
    chunk_size = max(1, int(PAYMENT_IMPORT_BULK_CHUNK_SIZE))
    batch: ImportBatch | None = existing_batch

    try:
        if not worker_mode:
            batch = start_import_batch(
                user=validated_user,
                source_type=source_type,
                file_name=safe_file_name,
                file_hash=file_hash,
            )
        else:
            assert batch is not None
            if batch.file_hash != file_hash:
                raise CsvValidationError(
                    "Staged CSV payload hash does not match ImportBatch.file_hash."
                )

        text_stream = io.TextIOWrapper(binary_stream, encoding="utf-8-sig", newline="")
        try:
            rows_iter = iter_csv_structure(text_stream, csv_headers)
        except CsvValidationError as exc:
            if worker_mode:
                raise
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

        try:
            with transaction.atomic():
                if worker_mode:
                    configure_worker_financial_timeouts(
                        statement_timeout_ms=statement_timeout_ms,
                        idle_in_transaction_timeout_ms=idle_in_transaction_timeout_ms,
                    )
                batch = ImportBatch.objects.select_for_update().get(pk=batch.pk)
                if batch.import_status != ImportBatch.ImportStatus.PROCESSING:
                    raise _BatchNotProcessingError(batch.import_status)

                def _stream_bytes_pos() -> int:
                    try:
                        return int(binary_stream.tell())
                    except Exception:
                        return 0

                if progress_guard is not None:
                    progress_guard.checkpoint(
                        current_phase=ImportJob.Phase.PARSING_AND_INGESTING,
                        processed_records=0,
                        bytes_processed=_stream_bytes_pos(),
                    )

                existing_order_ids: set[str] = set()
                existing_txn_ids: set[str] = set()
                parse_seen_order_ids: set[str] = set()
                parse_seen_txn_ids: set[str] = set()

                chunk_candidates: list[dict[str, Any]] = []
                chunk_seen_order_ids: set[str] = set()
                chunk_seen_txn_ids: set[str] = set()

                def _record_row_error(row_num: int, message: str) -> None:
                    if len(row_errors) < settings.MAX_IMPORT_ERROR_DETAILS:
                        row_errors.append({"row": row_num, "error": message})

                def _flush_transaction_chunk() -> None:
                    nonlocal successful_records, failed_records
                    if not chunk_candidates:
                        return
                    if progress_guard is not None:
                        progress_guard.begin_statement_timer()
                    try:
                        with transaction.atomic():
                            created_txns = model_class.objects.bulk_create(
                                [candidate["txn"] for candidate in chunk_candidates],
                                batch_size=chunk_size,
                            )
                            audit_entries = [
                                build_payment_created_audit_entry(
                                    txn=created_txn,
                                    txn_id_field=txn_id_field,
                                    created_action=created_action,
                                    entity_type=entity_type,
                                    entity_label=entity_label,
                                    user=validated_user,
                                    cleaned_fields=candidate["cleaned_fields"],
                                    import_batch=batch,
                                )
                                for created_txn, candidate in zip(created_txns, chunk_candidates)
                            ]
                            record_audit_logs_bulk(audit_entries, batch_size=chunk_size)
                        if progress_guard is not None:
                            progress_guard.end_statement_timer()
                    except IntegrityError as exc:
                        if progress_guard is not None:
                            progress_guard.end_statement_timer()
                        if not is_expected_unique_violation(
                            exc,
                            expected_constraints=unique_constraints,
                        ):
                            raise
                        # Conflicted chunk savepoint has rolled back; replay only this chunk row-by-row.
                        for replay_idx, candidate in enumerate(chunk_candidates, start=1):
                            if progress_guard is not None and replay_idx % 100 == 0:
                                progress_guard.checkpoint(
                                    current_phase=ImportJob.Phase.PARSING_AND_INGESTING,
                                    processed_records=successful_records + failed_records,
                                    bytes_processed=_stream_bytes_pos(),
                                )
                            replay_row_number = candidate["row_number"]
                            try:
                                with transaction.atomic():
                                    saved_order_id, saved_txn_id = _process_transaction_row(
                                        raw_row=candidate["raw_row"],
                                        batch=batch,
                                        user=validated_user,
                                        model_class=model_class,
                                        txn_id_field=txn_id_field,
                                        created_action=created_action,
                                        entity_type=entity_type,
                                        entity_label=entity_label,
                                        existing_order_ids=existing_order_ids,
                                        existing_txn_ids=existing_txn_ids,
                                        seen_order_ids=parse_seen_order_ids,
                                        seen_txn_ids=parse_seen_txn_ids,
                                    )
                                parse_seen_order_ids.add(saved_order_id)
                                parse_seen_txn_ids.add(saved_txn_id)
                                successful_records += 1
                            except _TransactionRowValidationError as row_exc:
                                failed_records += 1
                                _record_row_error(replay_row_number, row_exc.message)
                            except IntegrityError as row_ie:
                                if not is_expected_unique_violation(
                                    row_ie,
                                    expected_constraints=unique_constraints,
                                ):
                                    raise
                                failed_records += 1
                                _record_row_error(
                                    replay_row_number,
                                    f"Duplicate order_id or {txn_id_field} already exists.",
                                )
                    else:
                        parse_seen_order_ids.update(chunk_seen_order_ids)
                        parse_seen_txn_ids.update(chunk_seen_txn_ids)
                        successful_records += len(chunk_candidates)
                    finally:
                        chunk_candidates.clear()
                        chunk_seen_order_ids.clear()
                        chunk_seen_txn_ids.clear()
                        if progress_guard is not None:
                            progress_guard.checkpoint(
                                current_phase=ImportJob.Phase.PARSING_AND_INGESTING,
                                processed_records=successful_records + failed_records,
                                bytes_processed=_stream_bytes_pos(),
                            )

                for parse_chunk in _iter_parse_chunks(rows_iter, parse_chunk_size):
                    candidate_order_ids: set[str] = set()
                    candidate_txn_ids: set[str] = set()
                    for _, raw_row in parse_chunk:
                        if raw_row is None or "__row_error__" in raw_row:
                            continue
                        raw_order = (raw_row.get("order_id") or "").strip()
                        raw_txn = (raw_row.get(txn_id_field) or "").strip()
                        if raw_order and len(raw_order) <= MAX_IDENTIFIER_LENGTH:
                            candidate_order_ids.add(raw_order)
                        if raw_txn and len(raw_txn) <= MAX_IDENTIFIER_LENGTH:
                            candidate_txn_ids.add(raw_txn)

                    if progress_guard is not None:
                        progress_guard.begin_statement_timer()
                    try:
                        existing_order_ids.clear()
                        existing_order_ids.update(
                            fetch_existing_fn(
                                field_name="order_id",
                                candidates=candidate_order_ids,
                            )
                        )
                        existing_txn_ids.clear()
                        existing_txn_ids.update(
                            fetch_existing_fn(
                                field_name=txn_id_field,
                                candidates=candidate_txn_ids,
                            )
                        )
                    finally:
                        if progress_guard is not None:
                            progress_guard.end_statement_timer()

                    for row_number, raw_row in parse_chunk:
                        rows_scanned += 1
                        if progress_guard is not None and rows_scanned % 1000 == 0:
                            progress_guard.checkpoint(
                                current_phase=ImportJob.Phase.PARSING_AND_INGESTING,
                                processed_records=successful_records + failed_records,
                                bytes_processed=_stream_bytes_pos(),
                            )
                        try:
                            txn, cleaned_fields = _prepare_transaction_row_candidate(
                                raw_row=raw_row,
                                batch=batch,
                                user=validated_user,
                                model_class=model_class,
                                txn_id_field=txn_id_field,
                                existing_order_ids=existing_order_ids,
                                existing_txn_ids=existing_txn_ids,
                                seen_order_ids=parse_seen_order_ids,
                                seen_txn_ids=parse_seen_txn_ids,
                                chunk_seen_order_ids=chunk_seen_order_ids,
                                chunk_seen_txn_ids=chunk_seen_txn_ids,
                            )
                        except _TransactionRowValidationError as exc:
                            failed_records += 1
                            _record_row_error(row_number, exc.message)
                            continue

                        chunk_seen_order_ids.add(cleaned_fields["order_id"])
                        chunk_seen_txn_ids.add(cleaned_fields[txn_id_field])
                        chunk_candidates.append(
                            {
                                "row_number": row_number,
                                "raw_row": raw_row,
                                "txn": txn,
                                "cleaned_fields": cleaned_fields,
                            }
                        )
                        if len(chunk_candidates) >= chunk_size:
                            _flush_transaction_chunk()

                    # Flush any remaining partial DB chunk inside this parse chunk before clearing duplicate state.
                    _flush_transaction_chunk()
                    parse_seen_order_ids.clear()
                    parse_seen_txn_ids.clear()
                    existing_order_ids.clear()
                    existing_txn_ids.clear()

                total_records = successful_records + failed_records
                if successful_records == 0:
                    raise _ZeroSuccessfulRowsError()

                if progress_guard is not None:
                    progress_guard.checkpoint(
                        current_phase=ImportJob.Phase.FINALIZING,
                        processed_records=total_records,
                        bytes_processed=staged_file_size if staged_file_size is not None else _stream_bytes_pos(),
                    )
                    progress_guard.begin_statement_timer()
                try:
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
                    if worker_mode:
                        finalize_worker_import_batch_and_job(
                            batch=batch,
                            execution_token=execution_token,
                            total_records=total_records,
                            settlements_created=0,
                            error_summary=row_errors,
                            bytes_processed=(
                                staged_file_size if staged_file_size is not None else _stream_bytes_pos()
                            ),
                        )
                        if progress_guard is not None:
                            progress_guard.mark_commit_in_flight()
                finally:
                    if progress_guard is not None:
                        progress_guard.end_statement_timer()
            if progress_guard is not None:
                progress_guard.mark_commit_confirmed()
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
        except _ZeroSuccessfulRowsError as exc:
            total_records = successful_records + failed_records
            if worker_mode:
                raise ZeroSuccessfulRowsImportError(
                    f"All data rows failed validation; zero {resource_label}s were imported.",
                    summary={
                        "total_records": total_records,
                        "failed_records": failed_records,
                        "error_details": list(row_errors),
                    },
                ) from exc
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
            if worker_mode:
                raise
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
    finally:
        try:
            if text_stream is not None:
                text_stream.detach()
        finally:
            if is_spooled_stream:
                binary_stream.close()
