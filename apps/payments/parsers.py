"""Custom DRF JSON parser that preserves decimal literals using Decimal."""

import json
from decimal import Decimal

from django.conf import settings
from rest_framework.exceptions import ParseError
from rest_framework.parsers import JSONParser


def _reject_json_constant(constant: str) -> None:
    """Reject non-standard unquoted JSON numeric constants like NaN or Infinity."""
    raise ValueError(f"Non-standard JSON numeric constant '{constant}' is not allowed.")


class DecimalSafeJSONParser(JSONParser):
    """
    Parse incoming JSON payloads without converting decimal numbers to Python float.

    Floating-point JSON tokens (e.g. `10.5`, `10.555`, `1e50`) are parsed directly into
    `decimal.Decimal` so fractional precision is never altered before validation.
    """

    def parse(self, stream, media_type=None, parser_context=None):
        parser_context = parser_context or {}
        encoding = parser_context.get("encoding") or settings.DEFAULT_CHARSET or "utf-8"

        try:
            raw_bytes = stream.read()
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
