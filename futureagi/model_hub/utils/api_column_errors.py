"""Classify failures of a dataset API-column call into safe per-cell errors.

Messages are fixed, human-readable texts (never raw transport/exception strings,
which can carry resolved Secret query parameters or internal hosts). Used both
at runtime and by the legacy failed-cell scrub migration.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from model_hub.utils.api_column_request import (
    ADDRESS_REFUSED_MESSAGE,
    HOST_NOT_RESOLVED_MESSAGE,
    INVALID_HEADER_MESSAGE,
    INVALID_URL_MESSAGE,
    SECRET_NOT_FOUND_MESSAGE,
    URL_CREDENTIALS_MESSAGE,
    ApiColumnError,
)


@dataclass(frozen=True)
class ApiColumnCellError:
    """A handled API-call failure for one cell. ``message`` is safe to store and show."""

    code: str
    message: str
    status_code: int | None = None

    def value_infos(self) -> dict[str, Any]:
        infos: dict[str, Any] = {"reason": self.message, "error_code": self.code}
        if self.status_code is not None:
            infos["response_status"] = self.status_code
        return infos


UNEXPECTED_API_CALL_ERROR = ApiColumnCellError(
    code="unexpected",
    message="Unexpected error while calling the API.",
)
TLS_ERROR = ApiColumnCellError(
    "tls_error", "Could not establish a secure (TLS) connection to the API host."
)
TIMEOUT_ERROR = ApiColumnCellError("timeout", "The API did not respond in time.")
CONNECTION_ERROR = ApiColumnCellError(
    "connection_error", "Could not connect to the API host."
)
INVALID_JSON_ERROR = ApiColumnCellError(
    "invalid_json", "The API response was not valid JSON."
)
RESPONSE_TOO_LARGE_ERROR = ApiColumnCellError(
    "response_too_large", "The API response was too large."
)
INVALID_RESPONSE_ERROR = ApiColumnCellError(
    "invalid_response", "The API response could not be read."
)
INVALID_URL_ERROR = ApiColumnCellError("request_invalid", INVALID_URL_MESSAGE)
REQUEST_INVALID_ERROR = ApiColumnCellError(
    "request_invalid", "The API request could not be sent as configured."
)

_API_COLUMN_ERROR_CODES = {
    SECRET_NOT_FOUND_MESSAGE: "secret_unavailable",
    ADDRESS_REFUSED_MESSAGE: "address_refused",
    HOST_NOT_RESOLVED_MESSAGE: "host_not_resolved",
    URL_CREDENTIALS_MESSAGE: "url_credentials",
    INVALID_HEADER_MESSAGE: "request_invalid",
}

_LEGACY_HTTP_RE = re.compile(
    r"^(?:(\d{3})\s+(?:Client|Server)\s+Error|HTTP\s+(\d{3}))\b"
)
_BODY_LIMIT_RE = re.compile(r"URL body exceeds\b", re.IGNORECASE)
_TIMEOUT_RE = re.compile(r"timed out|Timeout", re.IGNORECASE)
_TLS_RE = re.compile(r"SSLError|CERTIFICATE_VERIFY_FAILED")
_CONNECTION_RE = re.compile(
    r"NewConnectionError|Max retries exceeded|Connection refused|"
    r"Failed to resolve|Name or service not known"
)
_JSON_RE = re.compile(r"Expecting value|JSONDecodeError")


def http_status_error(status_code: int) -> ApiColumnCellError:
    return ApiColumnCellError(
        code="http_error",
        message=f"The API returned HTTP {status_code}.",
        status_code=status_code,
    )


def api_column_error_cell(exc: ApiColumnError) -> ApiColumnCellError:
    """Map an ``ApiColumnError`` to a safe cell error."""
    message = str(exc).strip()
    code = _API_COLUMN_ERROR_CODES.get(message, "request_invalid")
    return ApiColumnCellError(
        code=code, message=message or REQUEST_INVALID_ERROR.message
    )


def classify_legacy_error_text(text: str | None) -> ApiColumnCellError:
    """Classify legacy raw error text stored on failed cells without keeping it.

    Returns a fixed safe ``ApiColumnCellError`` so secret-bearing URLs or
    exception payloads are never preserved.
    """
    raw = (text or "").strip()
    if not raw:
        return UNEXPECTED_API_CALL_ERROR
    if raw in _API_COLUMN_ERROR_CODES:
        return ApiColumnCellError(code=_API_COLUMN_ERROR_CODES[raw], message=raw)
    if raw == INVALID_URL_MESSAGE:
        return INVALID_URL_ERROR

    http_match = _LEGACY_HTTP_RE.match(raw)
    if http_match:
        status_str = http_match.group(1) or http_match.group(2)
        if status_str:
            return http_status_error(int(status_str))

    if _TIMEOUT_RE.search(raw):
        return TIMEOUT_ERROR
    if _TLS_RE.search(raw):
        return TLS_ERROR
    if _CONNECTION_RE.search(raw):
        return CONNECTION_ERROR
    if _JSON_RE.search(raw):
        return INVALID_JSON_ERROR
    if _BODY_LIMIT_RE.search(raw):
        return RESPONSE_TOO_LARGE_ERROR
    return UNEXPECTED_API_CALL_ERROR
