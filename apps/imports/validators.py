"""Reusable CSV upload, structure, financial Decimal, currency, and date validators."""

import codecs
import csv
import hashlib
import io
import os
import tempfile
from collections.abc import Iterator
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import BinaryIO, TextIO

from django.conf import settings

ALLOWED_PAYMENT_STATUSES = ("SUCCESS", "FAILED", "PENDING")
MAX_MONETARY_AMOUNT = Decimal("9999999999.99")  # Matches DecimalField(max_digits=12, decimal_places=2)
CSV_READ_CHUNK_SIZE = 64 * 1024  # 64 KB chunks for bounded streaming reads
STREAM_SPOOL_MAX_BYTES = 2 * 1024 * 1024  # Spool unseekable streams up to 2 MB in memory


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


def _validate_csv_upload_metadata(uploaded_file) -> str:
    """Validate uploaded file presence, sanitized .csv filename, and declared size."""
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

    return safe_name


def _try_rewind_stream(uploaded_file) -> bool:
    """Rewind a stream to offset 0 when seekable, or return False if unseekable."""
    seek_fn = getattr(uploaded_file, "seek", None)
    if not callable(seek_fn):
        return False

    seekable_fn = getattr(uploaded_file, "seekable", None)
    if callable(seekable_fn):
        try:
            if not seekable_fn():
                return False
        except (io.UnsupportedOperation, OSError):
            return False

    try:
        seek_fn(0)
    except (io.UnsupportedOperation, OSError):
        return False
    return True


def validate_csv_upload_stream(uploaded_file) -> tuple[str, str, BinaryIO]:
    """
    Stream-validate CSV presence, extension, size, NUL bytes, and strict UTF-8 encoding.

    Reads the upload in 64 KB chunks while computing SHA-256 and validating UTF-8
    incrementally without materializing the full file string in memory. Rewinds
    seekable streams or spools unseekable streams (up to 2 MB in memory) without
    closing the caller's stream. Returns `(safe_file_name, file_hash_sha256, binary_stream)`.
    """
    safe_name = _validate_csv_upload_metadata(uploaded_file)
    is_seekable = _try_rewind_stream(uploaded_file)

    hasher = hashlib.sha256()
    decoder = codecs.getincrementaldecoder("utf-8-sig")(errors="strict")
    total_bytes = 0
    has_non_whitespace = False
    spooled_file: tempfile.SpooledTemporaryFile[bytes] | None = (
        None
        if is_seekable
        else tempfile.SpooledTemporaryFile(max_size=STREAM_SPOOL_MAX_BYTES, mode="w+b")
    )

    try:
        for chunk in _iter_file_chunks(uploaded_file):
            if not chunk:
                continue
            total_bytes += len(chunk)
            if total_bytes > settings.MAX_CSV_UPLOAD_SIZE_BYTES:
                raise CsvValidationError("Uploaded CSV file exceeds the 10 MB size limit.")
            if b"\x00" in chunk:
                raise CsvValidationError("Invalid CSV content: binary data is not allowed.")

            hasher.update(chunk)
            try:
                decoded_chunk = decoder.decode(chunk, final=False)
            except UnicodeDecodeError as exc:
                raise CsvValidationError(
                    "CSV file must be encoded in valid UTF-8 or UTF-8 with BOM."
                ) from exc

            if not has_non_whitespace and decoded_chunk.strip():
                has_non_whitespace = True

            if spooled_file is not None:
                spooled_file.write(chunk)

        try:
            trailing_text = decoder.decode(b"", final=True)
        except UnicodeDecodeError as exc:
            raise CsvValidationError(
                "CSV file must be encoded in valid UTF-8 or UTF-8 with BOM."
            ) from exc

        if not has_non_whitespace and trailing_text.strip():
            has_non_whitespace = True

        if total_bytes == 0 or not has_non_whitespace:
            raise CsvValidationError("Uploaded CSV file is empty.")

        if is_seekable:
            uploaded_file.seek(0)
            binary_stream: BinaryIO = uploaded_file
        else:
            assert spooled_file is not None
            spooled_file.seek(0)
            binary_stream = spooled_file

        return safe_name, hasher.hexdigest(), binary_stream
    except Exception:
        if spooled_file is not None:
            spooled_file.close()
        raise


def validate_csv_upload(uploaded_file) -> tuple[str, str, str]:
    """
    Validate file presence, extension, size, encoding, and content.

    Reads the upload in 64 KB chunks while computing SHA-256 and enforcing the
    10 MB maximum size on every chunk. Returns `(safe_file_name, file_hash_sha256, decoded_text)`.
    """
    safe_name = _validate_csv_upload_metadata(uploaded_file)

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


def _validate_csv_headers(
    raw_headers: list[str],
    required_headers: tuple[str, ...],
) -> list[str]:
    """Validate strict header naming, duplicates, missing required columns, and extras."""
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

    return headers


def _normalize_csv_row(
    headers: list[str],
    raw_row: list[str],
) -> dict[str, str] | None:
    """Normalize a raw csv.reader row into None (blank), error marker dict, or header map."""
    if not raw_row or all(cell.strip() == "" for cell in raw_row):
        return None

    if len(raw_row) != len(headers):
        return {
            "__row_error__": (
                f"Expected {len(headers)} columns, found {len(raw_row)}."
            )
        }

    return {
        header: raw_row[idx].strip() for idx, header in enumerate(headers)
    }


def iter_csv_structure(
    text_stream: TextIO,
    required_headers: tuple[str, ...],
) -> Iterator[tuple[int, dict[str, str] | None]]:
    """
    Validate CSV headers and lazily yield `(row_number, row_dict)` 1-based data rows.

    Validates headers and ensures at least one data row exists before returning the
    lazy generator. Never closes `text_stream`.
    """
    reader = csv.reader(text_stream)
    try:
        raw_headers = next(reader)
    except StopIteration as exc:
        raise CsvValidationError("Uploaded CSV file is empty.") from exc

    headers = _validate_csv_headers(raw_headers, required_headers)

    try:
        first_raw_row = next(reader)
    except StopIteration as exc:
        raise CsvValidationError(
            "CSV file contains headers only and has zero data rows."
        ) from exc

    def _iter_rows() -> Iterator[tuple[int, dict[str, str] | None]]:
        yield 2, _normalize_csv_row(headers, first_raw_row)
        for row_number, raw_row in enumerate(reader, start=3):
            yield row_number, _normalize_csv_row(headers, raw_row)

    return _iter_rows()


def parse_csv_structure(
    decoded_text: str,
    required_headers: tuple[str, ...],
) -> list[tuple[int, dict[str, str] | None]]:
    """
    Validate CSV headers and return 1-based data rows.

    Returns a list of `(row_number, row_dict)` where `row_dict` is `None` for
    empty data rows so per-row processors can report exact row-level errors.
    """
    return list(
        iter_csv_structure(
            io.StringIO(decoded_text, newline=""),
            required_headers,
        )
    )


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
