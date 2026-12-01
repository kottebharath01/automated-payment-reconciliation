"""Custom DRF JSON parsers enforcing bounded request sizes and Decimal precision."""

import io
import json
from decimal import Decimal

from django.conf import settings
from rest_framework.exceptions import ParseError
from rest_framework.parsers import JSONParser

DEFAULT_MAX_JSON_BODY_SIZE_BYTES = 1 * 1024 * 1024  # 1 MB
JSON_READ_CHUNK_SIZE = 64 * 1024  # 64 KB chunks for bounded stream reads


def _get_max_json_body_bytes() -> int:
    """Return configured JSON request body cap in bytes (defaults to 1 MB)."""
    configured = getattr(settings, "MAX_JSON_BODY_SIZE_BYTES", DEFAULT_MAX_JSON_BODY_SIZE_BYTES)
    if isinstance(configured, bool) or not isinstance(configured, int) or configured <= 0:
        return DEFAULT_MAX_JSON_BODY_SIZE_BYTES
    return configured


def _reject_json_constant(constant: str) -> None:
    """Reject non-standard unquoted JSON numeric constants like NaN or Infinity."""
    raise ValueError(f"Non-standard JSON numeric constant '{constant}' is not allowed.")


def _check_declared_content_length(parser_context: dict | None, max_bytes: int) -> None:
    """Fail fast when a valid Content-Length header already exceeds `max_bytes`."""
    request = (parser_context or {}).get("request")
    meta = getattr(request, "META", None)
    if not isinstance(meta, dict):
        return
    raw_len = meta.get("CONTENT_LENGTH") or meta.get("HTTP_CONTENT_LENGTH")
    if raw_len in (None, ""):
        return
    try:
        declared = int(raw_len)
    except (TypeError, ValueError):
        return
    if declared > max_bytes:
        raise ParseError("JSON request body exceeds the 1 MB maximum size limit.")


def _read_bounded_json_bytes(stream, *, max_bytes: int, parser_context: dict | None) -> bytes:
    """
    Read a JSON request stream safely up to `max_bytes` using bounded chunks.

    Does not depend on `Content-Length` being accurate or present, rejects streams
    that do not support bounded `read(size)` calls with `ParseError`, and never
    requests more than `remaining + 1` bytes per read.
    """
    _check_declared_content_length(parser_context, max_bytes)

    read_fn = getattr(stream, "read", None)
    if not callable(read_fn):
        raise ParseError("JSON request stream does not support bounded reads.")

    chunks: list[bytes] = []
    total_bytes = 0
    while True:
        remaining = max_bytes - total_bytes
        to_read = min(JSON_READ_CHUNK_SIZE, remaining + 1)
        try:
            chunk = read_fn(to_read)
        except TypeError as exc:
            raise ParseError("JSON request stream does not support bounded reads.") from exc
        if not chunk:
            break
        if isinstance(chunk, str):
            chunk = chunk.encode("utf-8")
        total_bytes += len(chunk)
        if total_bytes > max_bytes:
            raise ParseError("JSON request body exceeds the 1 MB maximum size limit.")
        chunks.append(chunk)

    return b"".join(chunks)


class BoundedJSONParser(JSONParser):
    """Standard DRF JSONParser protected by a strict 1 MB bounded stream read."""

    def parse(self, stream, media_type=None, parser_context=None):
        max_bytes = _get_max_json_body_bytes()
        raw_bytes = _read_bounded_json_bytes(
            stream,
            max_bytes=max_bytes,
            parser_context=parser_context,
        )
        return super().parse(
            io.BytesIO(raw_bytes),
            media_type=media_type,
            parser_context=parser_context,
        )


class DecimalSafeJSONParser(BoundedJSONParser):
    """
    Parse incoming JSON payloads up to 1 MB without converting decimals to Python float.

    Floating-point JSON tokens (e.g. `10.5`, `10.555`, `1e50`) are parsed directly into
    `decimal.Decimal` so fractional precision is never altered before validation.
    """

    def parse(self, stream, media_type=None, parser_context=None):
        parser_context = parser_context or {}
        encoding = parser_context.get("encoding") or settings.DEFAULT_CHARSET or "utf-8"
        max_bytes = _get_max_json_body_bytes()

        raw_bytes = _read_bounded_json_bytes(
            stream,
            max_bytes=max_bytes,
            parser_context=parser_context,
        )
        try:
            decoded_body = raw_bytes.decode(encoding, errors="strict")
            if not decoded_body.strip():
                return {}
            return json.loads(
                decoded_body,
                parse_float=Decimal,
                parse_constant=_reject_json_constant,
            )
        except (UnicodeDecodeError, ValueError) as exc:
            raise ParseError(f"JSON parse error - {exc}") from exc
