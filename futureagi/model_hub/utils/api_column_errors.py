"""Classify failures of a dataset API-column call into safe per-cell errors.

Both ``model_hub.views.dynamic_columns`` and ``model_hub.views.develop_dataset``
use this module, so it must not import either of them.

Messages are shown to users and stored on cells. They are fixed texts or the
fixed text of an ``ApiColumnError``, never the text of a transport error: that
can contain the request URL, and Secret params are sent in its query string.
"""

import json
import re
from dataclasses import dataclass
from typing import Any

import structlog
import urllib3

from model_hub.utils.api_column_request import (
    ADDRESS_REFUSED_MESSAGE,
    HOST_NOT_RESOLVED_MESSAGE,
    INVALID_HEADER_MESSAGE,
    INVALID_URL_MESSAGE,
    SECRET_NOT_FOUND_MESSAGE,
    URL_CREDENTIALS_MESSAGE,
    ApiColumnError,
)
from tfc.utils.ssrf_guard import BodyTooLarge

logger = structlog.get_logger(__name__)


@dataclass(frozen=True)
class ApiColumnCellError:
    """A handled API-call failure for one cell. ``message`` is safe to show."""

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

# Codes for the fixed messages of ``ApiColumnError``; any other is a request
# that could not be sent as configured.
_API_COLUMN_ERROR_CODES = {
    SECRET_NOT_FOUND_MESSAGE: "secret_unavailable",
    ADDRESS_REFUSED_MESSAGE: "address_refused",
    HOST_NOT_RESOLVED_MESSAGE: "host_not_resolved",
    URL_CREDENTIALS_MESSAGE: "url_credentials",
    INVALID_HEADER_MESSAGE: "request_invalid",
}
# ``SsrfResponse.raise_for_status`` raises a plain urllib3 ``HTTPError`` with
# this fixed text.
_HTTP_STATUS_TEXT = re.compile(r"HTTP (\d{3})")
_API_HTTP_STATUS_TEXT = re.compile(
    r"API request failed with status (\d{3})(?: \(.+\))?\."
)
# ``safe_fetch`` raises a plain ``ValueError`` with this fixed text when the
# response body is over its size limit.
_BODY_LIMIT_TEXT = re.compile(r"URL body exceeds \d+ byte limit\.")


def api_column_error_cell(exc: ApiColumnError) -> ApiColumnCellError:
    """The cell error for an ``ApiColumnError``, whose text is a fixed message."""
    message = str(exc)
    http_match = _API_HTTP_STATUS_TEXT.fullmatch(message)
    if http_match is not None:
        return ApiColumnCellError("http_error", message, int(http_match.group(1)))
    return ApiColumnCellError(
        _API_COLUMN_ERROR_CODES.get(message, "request_invalid"), message
    )


def handled_api_column_error(exc: ApiColumnError) -> ApiColumnCellError:
    """Log an ``ApiColumnError`` for one cell as a handled failure (a warning,
    without the traceback or its text) and return the cell error."""
    error = api_column_error_cell(exc)
    logger.warning(
        "api_column_call_failed", reason=error.code, error_type=type(exc).__name__
    )
    return error


def _transport_error(exc: BaseException) -> BaseException | None:
    """The urllib3 error behind ``exc``. ``safe_fetch`` raises a plain
    ``ValueError`` ``from None`` for it, which keeps it as ``__context__``."""
    if isinstance(exc, urllib3.exceptions.HTTPError):
        cause: BaseException = exc
    elif isinstance(exc, ValueError) and isinstance(
        exc.__context__, urllib3.exceptions.HTTPError
    ):
        cause = exc.__context__
    else:
        return None
    if isinstance(cause, urllib3.exceptions.MaxRetryError) and isinstance(
        cause.reason, BaseException
    ):
        cause = cause.reason
    return cause


def classify_api_call_error(
    exc: BaseException, *, after_response: bool = False
) -> ApiColumnCellError | None:
    """Return the handled cell error for ``exc``, or None if it is unexpected.

    ``after_response`` is True when ``exc`` was raised after the request
    returned a response, while its body was decoded or parsed.
    """
    if isinstance(exc, ApiColumnError):
        return api_column_error_cell(exc)
    if isinstance(exc, BodyTooLarge):
        return RESPONSE_TOO_LARGE_ERROR
    if isinstance(exc, json.JSONDecodeError):
        return INVALID_JSON_ERROR
    if type(exc) is urllib3.exceptions.HTTPError:
        match = _HTTP_STATUS_TEXT.fullmatch(str(exc))
        if match is None:
            return ApiColumnCellError("http_error", "The API returned an HTTP error.")
        status_code = int(match.group(1))
        return ApiColumnCellError(
            "http_error", f"The API returned HTTP {status_code}.", status_code
        )
    # The request was sent and answered: a charset that cannot decode the
    # body, or a JSON body json.loads refuses (an over-long integer literal).
    if after_response and isinstance(exc, ValueError):
        return INVALID_RESPONSE_ERROR
    cause = _transport_error(exc)
    if cause is not None:
        # The body arrived but did not decode with its Content-Encoding.
        if isinstance(cause, urllib3.exceptions.DecodeError):
            return INVALID_RESPONSE_ERROR
        # NewConnectionError is a subclass of ConnectTimeoutError, so the
        # order of these checks matters.
        if isinstance(cause, urllib3.exceptions.SSLError):
            return TLS_ERROR
        if isinstance(
            cause,
            urllib3.exceptions.NewConnectionError | urllib3.exceptions.ProtocolError,
        ):
            return CONNECTION_ERROR
        if isinstance(cause, urllib3.exceptions.TimeoutError):
            return TIMEOUT_ERROR
        return CONNECTION_ERROR
    if isinstance(exc, TimeoutError):
        return TIMEOUT_ERROR
    # Other plain ValueErrors come up unwrapped from ``safe_fetch``: the body
    # size limit, a bad URL port (``parsed.port``), and http.client refusing a
    # header value with CR/LF or non-latin-1 text (UnicodeEncodeError is a
    # ValueError). Their text can hold the header value, so it is never logged.
    if type(exc) is ValueError:
        text = str(exc)
        if _BODY_LIMIT_TEXT.fullmatch(text):
            return RESPONSE_TOO_LARGE_ERROR
        if text.startswith("Port "):
            return INVALID_URL_ERROR
    if isinstance(exc, ValueError):
        return REQUEST_INVALID_ERROR
    return None
_LEGACY_HTTP_RE = re.compile(
    r"^(?:(\\d{3})\\s+(?:Client|Server)\\s+Error|HTTP\\s+(\\d{3}))\\b"
)
_BODY_LIMIT_RE = re.compile(r"URL body exceeds\\b", re.IGNORECASE)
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
