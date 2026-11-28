"""Reusable CSV upload, structure, financial Decimal, currency, and date validators."""

import csv
import hashlib
import io
import os
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from django.conf import settings

ALLOWED_PAYMENT_STATUSES = ("SUCCESS", "FAILED", "PENDING")
MAX_MONETARY_AMOUNT = Decimal("9999999999.99")  # Matches DecimalField(max_digits=12, decimal_places=2)
CSV_READ_CHUNK_SIZE = 64 * 1024  # 64 KB chunks for bounded streaming reads


class CsvValidationError(Exception):
    """Raised when an uploaded CSV file or cell value fails validation."""

    def __init__(self, message: str) -> None:
        self.message = message
        super().__init__(message)


def _iter_file_chunks(uploaded_file):
    """Yield raw byte chunks from an uploaded file without assuming .chunks()."""
    if hasattr(uploaded_file, "chunks"):
        yield from uploaded_file.chunks(chunk_size=CSV_READ_CHUNK_SIZE)
        return
    while True:
        chunk = uploaded_file.read(CSV_READ_CHUNK_SIZE)
        if not chunk:
            break
        yield chunk


def validate_csv_upload(uploaded_file) -> tuple[str, str, str]:
    """
    Validate file presence, extension, size, encoding, and content.

    Reads the upload in 64 KB chunks while computing SHA-256 and enforcing the
    10 MB maximum size on every chunk. Returns `(safe_file_name, file_hash_sha256, decoded_text)`.
    """
    if uploaded_file is None:
        raise CsvValidationError("No CSV file was provided.")

    raw_name = getattr(uploaded_file, "name", "") or ""
    safe_name = os.path.basename(raw_name).strip()
    if not safe_name or not safe_name.lower().endswith(".csv"):
        raise CsvValidationError("Only .csv files are accepted.")

    file_size = getattr(uploaded_file, "size", None)
    if file_size is not None and file_size == 0:
        raise CsvValidationError("Uploaded CSV file is empty.")
    if file_size is not None and file_size > settings.MAX_CSV_UPLOAD_SIZE_BYTES:
        raise CsvValidationError("Uploaded CSV file exceeds the 10 MB size limit.")

    if hasattr(uploaded_file, "seek"):
        uploaded_file.seek(0)

    hasher = hashlib.sha256()
    collected_chunks: list[bytes] = []
    total_bytes = 0

    for chunk in _iter_file_chunks(uploaded_file):
        total_bytes += len(chunk)
        if total_bytes > settings.MAX_CSV_UPLOAD_SIZE_BYTES:
            raise CsvValidationError("Uploaded CSV file exceeds the 10 MB size limit.")
        if b"\x00" in chunk:
            raise CsvValidationError("Invalid CSV content: binary data is not allowed.")
        hasher.update(chunk)
        collected_chunks.append(chunk)

    if hasattr(uploaded_file, "seek"):
        uploaded_file.seek(0)

    if total_bytes == 0:
        raise CsvValidationError("Uploaded CSV file is empty.")

    raw_bytes = b"".join(collected_chunks)
    try:
        decoded_text = raw_bytes.decode("utf-8-sig", errors="strict")
    except UnicodeDecodeError as exc:
        raise CsvValidationError(
            "CSV file must be encoded in valid UTF-8 or UTF-8 with BOM."
        ) from exc

    if not decoded_text.strip():
        raise CsvValidationError("Uploaded CSV file is empty.")

    return safe_name, hasher.hexdigest(), decoded_text


def parse_csv_structure(
    decoded_text: str,
    required_headers: tuple[str, ...],
) -> list[tuple[int, dict[str, str] | None]]:
    """
    Validate CSV headers and return 1-based data rows.

    Returns a list of `(row_number, row_dict)` where `row_dict` is `None` for
    empty data rows so per-row processors can report exact row-level errors.
    """
    reader = csv.reader(io.StringIO(decoded_text, newline=""))
    try:
        raw_headers = next(reader)
    except StopIteration as exc:
        raise CsvValidationError("Uploaded CSV file is empty.") from exc

    headers = [header.strip() for header in raw_headers]
    if not headers or any(header == "" for header in headers):
        raise CsvValidationError("CSV header row contains blank column names.")

    seen_headers: set[str] = set()
    duplicate_headers: list[str] = []
    for header in headers:
        if header in seen_headers and header not in duplicate_headers:
            duplicate_headers.append(header)
        seen_headers.add(header)
    if duplicate_headers:
        raise CsvValidationError(
            f"Duplicate CSV headers found: {', '.join(duplicate_headers)}."
        )

    required_set = set(required_headers)
    missing_headers = [header for header in required_headers if header not in seen_headers]
    if missing_headers:
        raise CsvValidationError(
            f"Missing required CSV headers: {', '.join(missing_headers)}."
        )

    extra_headers = [header for header in headers if header not in required_set]
    if extra_headers:
        raise CsvValidationError(
            f"Unexpected extra CSV headers found: {', '.join(extra_headers)}."
        )

    parsed_rows: list[tuple[int, dict[str, str] | None]] = []
    for row_number, raw_row in enumerate(reader, start=2):
        if not raw_row or all(cell.strip() == "" for cell in raw_row):
            parsed_rows.append((row_number, None))
            continue

        if len(raw_row) != len(headers):
            parsed_rows.append(
                (
                    row_number,
                    {
                        "__row_error__": (
                            f"Expected {len(headers)} columns, found {len(raw_row)}."
                        )
                    },
                )
            )
            continue

        row_dict = {
            header: raw_row[idx].strip() for idx, header in enumerate(headers)
        }
        parsed_rows.append((row_number, row_dict))

    if not parsed_rows:
        raise CsvValidationError("CSV file contains headers only and has zero data rows.")

    return parsed_rows


def validate_decimal_amount(
    raw_value: str | None,
    *,
    field_name: str,
    allow_zero: bool = False,
    allow_negative: bool = False,
    max_amount: Decimal = MAX_MONETARY_AMOUNT,
) -> Decimal:
    """
    Validate a monetary string using Decimal without silent rounding.

    Rejects NaN, Infinity, -Infinity, values exceeding `max_amount`, and values with
    more than 2 meaningful decimal places.
    """
    cleaned = (raw_value or "").strip()
    if not cleaned:
        raise CsvValidationError(f"{field_name} is required.")

    try:
        amount = Decimal(cleaned)
    except InvalidOperation as exc:
        raise CsvValidationError(f"{field_name} '{cleaned}' is not a valid decimal number.") from exc

    if not amount.is_finite():
        raise CsvValidationError(f"{field_name} must be a finite numeric value.")

    normalized = amount.normalize()
    exponent = normalized.as_tuple().exponent
    if isinstance(exponent, int) and exponent < -2:
        raise CsvValidationError(
            f"{field_name} '{cleaned}' must not have more than 2 decimal places."
        )

    if not allow_negative and not allow_zero and amount <= Decimal("0"):
        raise CsvValidationError(f"{field_name} must be greater than zero.")
    if not allow_negative and allow_zero and amount < Decimal("0"):
        raise CsvValidationError(f"{field_name} cannot be negative.")
    if abs(amount) > max_amount:
        raise CsvValidationError(
            f"{field_name} '{cleaned}' exceeds the maximum allowed value ({max_amount})."
        )

    try:
        return amount.quantize(Decimal("0.01"))
    except InvalidOperation as exc:
        raise CsvValidationError(
            f"{field_name} '{cleaned}' could not be represented with 2 decimal places."
        ) from exc


def validate_currency(raw_value: str | None) -> str:
    """Accept only V1 permitted currencies (INR or USD)."""
    cleaned = (raw_value or "").strip()
    if not cleaned:
        raise CsvValidationError("currency is required.")
    if cleaned not in settings.ALLOWED_CURRENCIES:
        allowed = ", ".join(settings.ALLOWED_CURRENCIES)
        raise CsvValidationError(
            f"Unsupported currency '{cleaned}'. Allowed currencies: {allowed}."
        )
    return cleaned


def validate_payment_status(raw_value: str | None) -> str:
    """Accept only SUCCESS, FAILED, or PENDING payment statuses."""
    cleaned = (raw_value or "").strip()
    if not cleaned:
        raise CsvValidationError("payment_status is required.")
    if cleaned not in ALLOWED_PAYMENT_STATUSES:
        allowed = ", ".join(ALLOWED_PAYMENT_STATUSES)
        raise CsvValidationError(
            f"Invalid payment_status '{cleaned}'. Allowed values: {allowed}."
        )
    return cleaned


def validate_aware_datetime(
    raw_value: str | None,
    *,
    field_name: str = "transaction_date",
) -> datetime:
    """Parse an ISO-8601 datetime string and require a timezone offset."""
    cleaned = (raw_value or "").strip()
    if not cleaned:
        raise CsvValidationError(f"{field_name} is required.")

    try:
        parsed = datetime.fromisoformat(cleaned)
    except ValueError as exc:
        raise CsvValidationError(
            f"{field_name} '{cleaned}' is not a valid ISO-8601 datetime."
        ) from exc

    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise CsvValidationError(
            f"{field_name} '{cleaned}' must be timezone-aware (include offset or Z)."
        )
    return parsed


def validate_settlement_date(
    raw_value: str | None,
    *,
    field_name: str = "settlement_date",
) -> date:
    """Parse a strict YYYY-MM-DD settlement date."""
    cleaned = (raw_value or "").strip()
    if not cleaned:
        raise CsvValidationError(f"{field_name} is required.")

    if len(cleaned) != 10:
        raise CsvValidationError(
            f"{field_name} '{cleaned}' must use YYYY-MM-DD format."
        )

    try:
        return date.fromisoformat(cleaned)
    except ValueError as exc:
        raise CsvValidationError(
            f"{field_name} '{cleaned}' is not a valid date."
        ) from exc
