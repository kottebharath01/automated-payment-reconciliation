"""Service layer for Bank Settlement CSV import (two-tier atomic) and read queries."""

import io
import itertools
import logging
from collections.abc import Iterator
from datetime import date, datetime
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from django.db.models import Count, Sum
from rest_framework import status
from rest_framework.exceptions import APIException, ValidationError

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
from apps.users.audit_services import record_audit_log, record_audit_logs_bulk
from apps.users.models import User
from apps.users.permissions import IsAdminOrFinanceRole, require_active_user_actor

logger = logging.getLogger(__name__)

_LOOKUP_CHUNK_SIZE = 5000
CSV_PARSE_CHUNK_SIZE = 5000
BANK_IMPORT_BULK_CHUNK_SIZE = 1000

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


def _fetch_existing_settlement_item_pairs(
    *,
    batch_id: int,
    settlement_ids: set[int],
    gateway_txn_ids: set[int],
) -> set[tuple[str, int]]:
    """
    Preload existing `(settlement_reference, gateway_transaction_id)` pairs for the active batch.

    Only executes SQL when both same-batch settlement IDs (created in earlier parse chunks of
    this batch) and resolved gateway transaction IDs are non-empty, keeping single-parse-chunk
    imports at zero item SELECT queries while bounding combined IN parameters within
    `_LOOKUP_CHUNK_SIZE`.
    """
    if not settlement_ids or not gateway_txn_ids:
        return set()

    lookup_limit = max(1, int(_LOOKUP_CHUNK_SIZE))
    dim_chunk_size = max(1, (lookup_limit - 1) // 2) if lookup_limit >= 3 else 1
    stl_id_list = sorted(settlement_ids)
    gw_id_list = sorted(gateway_txn_ids)
    existing_pairs: set[tuple[str, int]] = set()

    for stl_start in range(0, len(stl_id_list), dim_chunk_size):
        stl_chunk = stl_id_list[stl_start : stl_start + dim_chunk_size]
        for gw_start in range(0, len(gw_id_list), dim_chunk_size):
            gw_chunk = gw_id_list[gw_start : gw_start + dim_chunk_size]
            existing_pairs.update(
                BankSettlementItem.objects.filter(
                    settlement__import_batch_id=batch_id,
                    settlement_id__in=stl_chunk,
                    gateway_transaction_id__in=gw_chunk,
                ).values_list("settlement__settlement_reference", "gateway_transaction_id")
            )

    return existing_pairs


def _build_bank_settlement_audit_entry(
    *,
    settlement: BankSettlement,
    batch_id: int,
    user,
) -> dict:
    """Build the standardized AuditLog payload for a newly created BankSettlement header."""
    return {
        "user": user,
        "action": "BANK_SETTLEMENT_CREATED",
        "entity_type": "BANK_SETTLEMENT",
        "entity_id": settlement.id,
        "description": (
            f"Created BankSettlement '{settlement.settlement_reference}' "
            f"({settlement.currency} gross={settlement.gross_amount:.2f}, "
            f"net={settlement.net_amount:.2f}) in batch #{batch_id}."
        ),
        "metadata": {
            "settlement_reference": settlement.settlement_reference,
            "settlement_date": settlement.settlement_date.isoformat(),
            "currency": settlement.currency,
            "gross_amount": f"{settlement.gross_amount:.2f}",
            "net_amount": f"{settlement.net_amount:.2f}",
            "import_batch_id": batch_id,
        },
    }


def _validate_bank_row_inputs(
    *,
    raw_row: dict[str, str] | None,
    gateway_txns_by_id: dict[str, GatewayTransaction],
    conflicted_settlement_refs: set[str],
) -> tuple[dict, str, GatewayTransaction, Decimal]:
    """Validate common CSV row fields and return `(parsed_header, ref, gateway_txn, item_amount)`."""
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

    return parsed_header, settlement_ref, gateway_txn, item_amount


def _validate_unsaved_item_candidate(item: BankSettlementItem) -> None:
    """Run all BankSettlementItem field & domain checks before settlement FK is persisted."""
    errors: dict[str, list[str]] = {}
    try:
        item.clean_fields(exclude={"settlement", "gateway_transaction"})
    except DjangoValidationError as exc:
        errors.update(exc.message_dict)
    if item.gateway_transaction_id is None:
        errors["gateway_transaction"] = ["This field cannot be null."]
    try:
        item.clean()
    except DjangoValidationError as exc:
        errors.update(exc.message_dict)
    if errors:
        raise DjangoValidationError(errors)


def _prepare_settlement_row_candidate(
    *,
    row_number: int,
    raw_row: dict[str, str] | None,
    batch: ImportBatch,
    user,
    gateway_txns_by_id: dict[str, GatewayTransaction],
    settlement_cache: dict[str, BankSettlement],
    pending_headers_by_ref: dict[str, BankSettlement],
    seen_settlement_gw_pairs: set[tuple[str, int]],
    chunk_seen_pairs: set[tuple[str, int]],
    conflicted_settlement_refs: set[str],
) -> tuple[BankSettlement, bool, BankSettlementItem, str, int]:
    """
    Validate one Bank CSV row without executing SQL and return unsaved candidate objects.

    Validates both header and item before adding any new header into `pending_headers_by_ref`
    so an invalid item never queues an orphan header.
    """
    parsed_header, settlement_ref, gateway_txn, item_amount = _validate_bank_row_inputs(
        raw_row=raw_row,
        gateway_txns_by_id=gateway_txns_by_id,
        conflicted_settlement_refs=conflicted_settlement_refs,
    )
    gateway_txn_id = gateway_txn.gateway_transaction_id
    pair = (settlement_ref, gateway_txn.id)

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
        if pair in seen_settlement_gw_pairs or pair in chunk_seen_pairs:
            raise BankRowValidationError(
                f"Duplicate gateway_transaction_id '{gateway_txn_id}' within settlement '{settlement_ref}'."
            )
        settlement = existing_settlement
        is_new_header = False
    elif settlement_ref in pending_headers_by_ref:
        pending_settlement = pending_headers_by_ref[settlement_ref]
        if not _header_matches_existing(pending_settlement, parsed_header):
            raise BankRowValidationError(
                f"Settlement header values for '{settlement_ref}' do not match earlier rows in this file."
            )
        if pair in seen_settlement_gw_pairs or pair in chunk_seen_pairs:
            raise BankRowValidationError(
                f"Duplicate gateway_transaction_id '{gateway_txn_id}' within settlement '{settlement_ref}'."
            )
        settlement = pending_settlement
        is_new_header = False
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
        is_new_header = True

    item = BankSettlementItem(
        settlement=settlement,
        gateway_transaction=gateway_txn,
        item_amount=item_amount,
        row_number=row_number,
    )
    try:
        if settlement.pk is not None:
            item.full_clean_for_import()
        else:
            _validate_unsaved_item_candidate(item)
    except DjangoValidationError as exc:
        raise BankRowValidationError(_format_django_validation_error(exc)) from exc

    return settlement, is_new_header, item, settlement_ref, gateway_txn.id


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
    parsed_header, settlement_ref, gateway_txn, item_amount = _validate_bank_row_inputs(
        raw_row=raw_row,
        gateway_txns_by_id=gateway_txns_by_id,
        conflicted_settlement_refs=conflicted_settlement_refs,
    )
    gateway_txn_id = gateway_txn.gateway_transaction_id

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
            **_build_bank_settlement_audit_entry(
                settlement=settlement,
                batch_id=batch.id,
                user=user,
            )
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


def import_bank_settlements_csv(
    *,
    user,
    uploaded_file,
    existing_batch: ImportBatch | None = None,
    worker_mode: bool = False,
    execution_token=None,
    progress_guard=None,
    statement_timeout_ms: int | None = None,
    idle_in_transaction_timeout_ms: int | None = None,
    staged_file_size: int | None = None,
) -> dict:
    """
    Validate and stream-ingest a Bank Settlement CSV using the Two-Tier Atomic Batch Strategy.

    Validates the upload stream incrementally, lazily iterates CSV rows in bounded parse
    chunks (`CSV_PARSE_CHUNK_SIZE`), locks the ImportBatch row FOR UPDATE for the duration of
    the outer transaction so concurrent stale-batch recovery cannot interfere, populates
    parse-chunk-local caches and conditional same-batch item-pair lookups, ingests validated
    DB chunks (`BANK_IMPORT_BULK_CHUNK_SIZE`) inside chunk-level savepoints (replaying only
    conflicted chunks row-by-row on expected UniqueViolations) before clearing parse-chunk
    caches, prevents orphan headers or stale cache entries, and rolls back the whole batch on
    unexpected database or AuditLog failures. When `worker_mode=True`, applies transaction
    timeouts, lease/keepalive checkpoints, atomic ImportJob finalization, and clean exception
    propagation for retry/failure orchestration.
    """
    validated_user = require_active_user_actor(
        user,
        allowed_roles=(User.Role.ADMIN, User.Role.FINANCE),
        message=IsAdminOrFinanceRole.message,
    )

    if worker_mode and existing_batch is None:
        raise ValueError("worker_mode=True requires existing_batch.")

    try:
        safe_file_name, file_hash, binary_stream = validate_csv_upload_stream(uploaded_file)
    except CsvValidationError as exc:
        if worker_mode:
            raise
        raise ValidationError({"file": exc.message}) from exc

    is_spooled_stream = binary_stream is not uploaded_file
    text_stream: io.TextIOWrapper | None = None
    row_errors: list[dict] = []
    successful_records = 0
    failed_records = 0
    settlements_created = 0
    rows_scanned = 0
    conflicted_settlement_refs: set[str] = set()
    parse_chunk_size = max(1, int(CSV_PARSE_CHUNK_SIZE))
    chunk_size = max(1, int(BANK_IMPORT_BULK_CHUNK_SIZE))
    batch: ImportBatch | None = existing_batch

    try:
        if not worker_mode:
            batch = start_import_batch(
                user=validated_user,
                source_type=ImportBatch.SourceType.BANK,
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
            rows_iter = iter_csv_structure(text_stream, BANK_CSV_HEADERS)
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

                gateway_txns_by_id: dict[str, GatewayTransaction] = {}
                settlement_cache: dict[str, BankSettlement] = {}
                seen_settlement_gw_pairs: set[tuple[str, int]] = set()

                chunk_candidates: list[dict] = []
                pending_headers_by_ref: dict[str, BankSettlement] = {}
                chunk_seen_pairs: set[tuple[str, int]] = set()

                def _record_row_error(row_num: int, message: str) -> None:
                    if len(row_errors) < settings.MAX_IMPORT_ERROR_DETAILS:
                        row_errors.append({"row": row_num, "error": message})

                def _replay_settlement_chunk_row_by_row() -> None:
                    nonlocal successful_records, failed_records, settlements_created
                    for replay_idx, candidate in enumerate(chunk_candidates, start=1):
                        if progress_guard is not None and replay_idx % 100 == 0:
                            progress_guard.checkpoint(
                                current_phase=ImportJob.Phase.PARSING_AND_INGESTING,
                                processed_records=successful_records + failed_records,
                                bytes_processed=_stream_bytes_pos(),
                            )
                        replay_row_number = candidate["row_number"]
                        replay_raw_row = candidate["raw_row"]
                        try:
                            with transaction.atomic():
                                created_header = _process_settlement_row(
                                    row_number=replay_row_number,
                                    raw_row=replay_raw_row,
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
                        except BankRowValidationError as row_exc:
                            failed_records += 1
                            _record_row_error(replay_row_number, row_exc.message)
                        except IntegrityError as row_ie:
                            if is_expected_unique_violation(
                                row_ie,
                                expected_constraints=BANK_SETTLEMENT_REF_UNIQUE_CONSTRAINTS,
                            ):
                                failed_records += 1
                                conflicted_ref = (
                                    (replay_raw_row.get("settlement_reference") or "").strip()
                                    if isinstance(replay_raw_row, dict)
                                    else ""
                                )
                                if conflicted_ref:
                                    conflicted_settlement_refs.add(conflicted_ref)
                                _record_row_error(
                                    replay_row_number,
                                    (
                                        f"Settlement reference '{conflicted_ref}' was already "
                                        "imported and cannot be overwritten."
                                    )
                                    if conflicted_ref
                                    else "Settlement reference already exists and cannot be overwritten.",
                                )
                            elif is_expected_unique_violation(
                                row_ie,
                                expected_constraints=BANK_SETTLEMENT_ITEM_UNIQUE_CONSTRAINTS,
                            ):
                                failed_records += 1
                                _record_row_error(
                                    replay_row_number,
                                    "Duplicate gateway transaction for this settlement already exists.",
                                )
                            else:
                                raise

                def _flush_bank_chunk() -> None:
                    nonlocal successful_records, settlements_created
                    if not chunk_candidates:
                        return
                    new_headers = list(pending_headers_by_ref.values())
                    if progress_guard is not None:
                        progress_guard.begin_statement_timer()
                    try:
                        with transaction.atomic():
                            if new_headers:
                                created_headers = BankSettlement.objects.bulk_create(
                                    new_headers,
                                    batch_size=chunk_size,
                                )
                                audit_entries = [
                                    _build_bank_settlement_audit_entry(
                                        settlement=created_stl,
                                        batch_id=batch.id,
                                        user=validated_user,
                                    )
                                    for created_stl in created_headers
                                ]
                                record_audit_logs_bulk(audit_entries, batch_size=chunk_size)

                            items_to_insert: list[BankSettlementItem] = []
                            for candidate in chunk_candidates:
                                item = candidate["item"]
                                # Re-assign settlement so items pointing to newly bulk-created headers get settlement_id.
                                item.settlement = candidate["settlement"]
                                try:
                                    item.full_clean_for_import()
                                except DjangoValidationError as item_exc:
                                    raise BankRowValidationError(
                                        _format_django_validation_error(item_exc)
                                    ) from item_exc
                                items_to_insert.append(item)

                            if items_to_insert:
                                BankSettlementItem.objects.bulk_create(
                                    items_to_insert,
                                    batch_size=chunk_size,
                                )
                        if progress_guard is not None:
                            progress_guard.end_statement_timer()
                    except IntegrityError as exc:
                        if progress_guard is not None:
                            progress_guard.end_statement_timer()
                        if not (
                            is_expected_unique_violation(
                                exc,
                                expected_constraints=BANK_SETTLEMENT_REF_UNIQUE_CONSTRAINTS,
                            )
                            or is_expected_unique_violation(
                                exc,
                                expected_constraints=BANK_SETTLEMENT_ITEM_UNIQUE_CONSTRAINTS,
                            )
                        ):
                            raise
                        # Conflicted chunk savepoint rolled back without mutating `settlement_cache`.
                        _replay_settlement_chunk_row_by_row()
                    else:
                        for stl_ref, stl in pending_headers_by_ref.items():
                            settlement_cache[stl_ref] = stl
                        seen_settlement_gw_pairs.update(chunk_seen_pairs)
                        settlements_created += len(new_headers)
                        successful_records += len(chunk_candidates)
                    finally:
                        chunk_candidates.clear()
                        pending_headers_by_ref.clear()
                        chunk_seen_pairs.clear()
                        if progress_guard is not None:
                            progress_guard.checkpoint(
                                current_phase=ImportJob.Phase.PARSING_AND_INGESTING,
                                processed_records=successful_records + failed_records,
                                bytes_processed=_stream_bytes_pos(),
                            )

                for parse_chunk in _iter_parse_chunks(rows_iter, parse_chunk_size):
                    candidate_gw_txn_ids: set[str] = set()
                    candidate_settlement_refs: set[str] = set()
                    for _, raw_row in parse_chunk:
                        if raw_row is None or "__row_error__" in raw_row:
                            continue
                        raw_gw = (raw_row.get("gateway_transaction_id") or "").strip()
                        raw_stl = (raw_row.get("settlement_reference") or "").strip()
                        if raw_gw and len(raw_gw) <= MAX_IDENTIFIER_LENGTH:
                            candidate_gw_txn_ids.add(raw_gw)
                        if raw_stl and len(raw_stl) <= MAX_IDENTIFIER_LENGTH:
                            candidate_settlement_refs.add(raw_stl)

                    if progress_guard is not None:
                        progress_guard.begin_statement_timer()
                    try:
                        gateway_txns_by_id.clear()
                        gateway_txns_by_id.update(
                            _fetch_gateway_transactions_by_id(candidate_gw_txn_ids)
                        )
                        settlement_cache.clear()
                        settlement_cache.update(
                            _fetch_bank_settlements_by_ref(candidate_settlement_refs)
                        )
                        seen_settlement_gw_pairs.clear()
                        same_batch_settlement_ids = {
                            stl.id
                            for stl in settlement_cache.values()
                            if stl.import_batch_id == batch.id and stl.id is not None
                        }
                        gateway_txn_pks = {
                            gw.id for gw in gateway_txns_by_id.values() if gw.id is not None
                        }
                        seen_settlement_gw_pairs.update(
                            _fetch_existing_settlement_item_pairs(
                                batch_id=batch.id,
                                settlement_ids=same_batch_settlement_ids,
                                gateway_txn_ids=gateway_txn_pks,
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
                            settlement, is_new_header, item, settlement_ref, gateway_pk = (
                                _prepare_settlement_row_candidate(
                                    row_number=row_number,
                                    raw_row=raw_row,
                                    batch=batch,
                                    user=validated_user,
                                    gateway_txns_by_id=gateway_txns_by_id,
                                    settlement_cache=settlement_cache,
                                    pending_headers_by_ref=pending_headers_by_ref,
                                    seen_settlement_gw_pairs=seen_settlement_gw_pairs,
                                    chunk_seen_pairs=chunk_seen_pairs,
                                    conflicted_settlement_refs=conflicted_settlement_refs,
                                )
                            )
                        except BankRowValidationError as exc:
                            failed_records += 1
                            _record_row_error(row_number, exc.message)
                            continue

                        if is_new_header:
                            pending_headers_by_ref[settlement_ref] = settlement
                        chunk_seen_pairs.add((settlement_ref, gateway_pk))
                        chunk_candidates.append(
                            {
                                "row_number": row_number,
                                "raw_row": raw_row,
                                "settlement": settlement,
                                "item": item,
                            }
                        )
                        if len(chunk_candidates) >= chunk_size:
                            _flush_bank_chunk()

                    # Mandatory flush-before-clear: persist trailing DB chunk before clearing parse-chunk state.
                    _flush_bank_chunk()
                    gateway_txns_by_id.clear()
                    settlement_cache.clear()
                    seen_settlement_gw_pairs.clear()

                total_records = successful_records + failed_records
                if successful_records == 0:
                    raise _ZeroSuccessfulRowsError()

                if progress_guard is not None:
                    progress_guard.checkpoint(
                        current_phase=ImportJob.Phase.FINALIZING,
                        processed_records=total_records,
                        bytes_processed=(
                            staged_file_size if staged_file_size is not None else _stream_bytes_pos()
                        ),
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
                    if worker_mode:
                        finalize_worker_import_batch_and_job(
                            batch=batch,
                            execution_token=execution_token,
                            total_records=total_records,
                            settlements_created=settlements_created,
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
        except _ZeroSuccessfulRowsError as exc:
            total_records = successful_records + failed_records
            if worker_mode:
                raise ZeroSuccessfulRowsImportError(
                    "All data rows failed validation; zero settlement items were imported.",
                    summary={
                        "total_records": total_records,
                        "failed_records": failed_records,
                        "error_details": list(row_errors),
                    },
                ) from exc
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
            if worker_mode:
                raise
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
    finally:
        try:
            if text_stream is not None:
                text_stream.detach()
        finally:
            if is_spooled_stream:
                binary_stream.close()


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
