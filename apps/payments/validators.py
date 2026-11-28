"""Payment transaction domain validators reusing shared Phase 3 rules."""

from datetime import datetime
from decimal import Decimal
from typing import Any

from django.core.exceptions import ValidationError as DjangoValidationError
from django.utils import timezone

from apps.imports.models import ImportBatch
from apps.imports.validators import (
    MAX_MONETARY_AMOUNT,
    CsvValidationError,
    validate_aware_datetime,
    validate_currency,
    validate_decimal_amount,
    validate_payment_status,
)

MAX_IDENTIFIER_LENGTH = 100


def validate_transaction_identifier(
    raw_value: Any,
    *,
    field_name: str,
    max_length: int = MAX_IDENTIFIER_LENGTH,
) -> str:
    """
    Validate a case-sensitive payment or order identifier.

    Trims outer whitespace while preserving character case, and rejects empty,
    non-string, overly long, or control-character-containing identifiers.
    """
    if not isinstance(raw_value, str):
        raise DjangoValidationError(f"{field_name} must be a non-empty string.")

    cleaned = raw_value.strip()
    if not cleaned:
        raise DjangoValidationError(f"{field_name} is required and cannot be blank.")
    if len(cleaned) > max_length:
        raise DjangoValidationError(
            f"{field_name} must not exceed {max_length} characters."
        )
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise DjangoValidationError(
            f"{field_name} contains invalid control characters."
        )
    return cleaned


def validate_monetary_amount(
    raw_value: Any,
    *,
    field_name: str = "amount",
    allow_zero: bool = False,
    allow_negative: bool = False,
    max_amount: Decimal = MAX_MONETARY_AMOUNT,
) -> Decimal:
    """
    Validate a monetary value using Decimal without silent rounding.

    Rejects Python float and bool values immediately, then delegates precision,
    sign, and range checks to `apps.imports.validators.validate_decimal_amount`.
    """
    if raw_value is None:
        raise DjangoValidationError(f"{field_name} is required.")
    if isinstance(raw_value, bool):
        raise DjangoValidationError(f"{field_name} must be a decimal number, not a boolean.")
    if isinstance(raw_value, float):
        raise DjangoValidationError(
            f"{field_name} must be provided as Decimal or string, never float."
        )
    if not isinstance(raw_value, (str, int, Decimal)):
        raise DjangoValidationError(f"{field_name} must be a valid decimal number.")

    try:
        return validate_decimal_amount(
            str(raw_value),
            field_name=field_name,
            allow_zero=allow_zero,
            allow_negative=allow_negative,
            max_amount=max_amount,
        )
    except CsvValidationError as exc:
        raise DjangoValidationError(exc.message) from exc


def validate_payment_currency(raw_value: Any) -> str:
    """Validate currency via the shared V1 INR/USD validator."""
    if not isinstance(raw_value, str):
        raise DjangoValidationError("currency must be a string ('INR' or 'USD').")
    try:
        return validate_currency(raw_value)
    except CsvValidationError as exc:
        raise DjangoValidationError(exc.message) from exc


def validate_transaction_status(raw_value: Any) -> str:
    """Validate payment_status via the shared V1 status validator."""
    if not isinstance(raw_value, str):
        raise DjangoValidationError(
            "payment_status must be one of: SUCCESS, FAILED, PENDING."
        )
    try:
        return validate_payment_status(raw_value)
    except CsvValidationError as exc:
        raise DjangoValidationError(exc.message) from exc


def validate_payment_datetime(
    raw_value: Any,
    *,
    field_name: str = "transaction_date",
) -> datetime:
    """
    Validate a timezone-aware ISO-8601 datetime string or aware datetime object.

    Rejects naive datetimes and date-only strings cleanly.
    """
    if isinstance(raw_value, datetime):
        if not timezone.is_aware(raw_value):
            raise DjangoValidationError(
                f"{field_name} must be timezone-aware (include offset or Z)."
            )
        return raw_value

    if isinstance(raw_value, str):
        try:
            return validate_aware_datetime(raw_value, field_name=field_name)
        except CsvValidationError as exc:
            raise DjangoValidationError(exc.message) from exc

    raise DjangoValidationError(
        f"{field_name} must be a timezone-aware ISO-8601 datetime."
    )


def validate_import_batch_eligibility(
    import_batch: ImportBatch,
    *,
    expected_source_type: str,
) -> ImportBatch:
    """
    Enforce Phase 3 source-type and reconciliation-eligibility rules on ImportBatch links.

    Rejects wrong source types, PROCESSING batches, FAILED batches, and COMPLETED
    batches with zero successful records.
    """
    if import_batch.source_type != expected_source_type:
        raise DjangoValidationError(
            f"ImportBatch #{import_batch.id} has source_type '{import_batch.source_type}', "
            f"expected '{expected_source_type}'."
        )
    if not import_batch.is_eligible_for_reconciliation:
        raise DjangoValidationError(
            f"ImportBatch #{import_batch.id} (status={import_batch.import_status}, "
            f"successful_records={import_batch.successful_records}) is not eligible."
        )
    return import_batch
