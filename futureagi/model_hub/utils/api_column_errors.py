"""Classify failures of a dataset API-column call into safe per-cell errors.

Both ``model_hub.views.dynamic_columns`` and ``model_hub.views.develop_dataset``
use this module, so it must not import either of them.

Messages are shown to users and stored on cells. They never include
``str(exc)``: the text of ``HTTPError`` and ``ConnectionError`` contains the
request URL, and Secret params are sent in its query string.
"""

from dataclasses import dataclass
from typing import Any

import requests
from django.core.exceptions import ValidationError

from model_hub.models.api_key import SecretModel

SECRET_UNAVAILABLE_MESSAGE = (
    "A secret used by this column is missing or not accessible. "
    "Update the column configuration."
)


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


def _response_status(exc: requests.RequestException) -> int | None:
    # ``Response.__bool__`` is ``response.ok``, so an error response is falsy.
    status_code = getattr(exc.response, "status_code", None)
    return status_code if isinstance(status_code, int) else None


def classify_api_call_error(exc: BaseException) -> ApiColumnCellError | None:
    """Return the handled cell error for ``exc``, or None if it is unexpected."""
    if isinstance(exc, SecretModel.DoesNotExist | ValidationError):
        return ApiColumnCellError("secret_unavailable", SECRET_UNAVAILABLE_MESSAGE)
    if not isinstance(exc, requests.RequestException):
        return None
    # SSLError and ConnectTimeout are subclasses of ConnectionError, so the
    # order of these checks matters.
    if isinstance(exc, requests.exceptions.SSLError):
        return ApiColumnCellError(
            "tls_error",
            "Could not establish a secure (TLS) connection to the API host.",
        )
    if isinstance(exc, requests.exceptions.Timeout):
        return ApiColumnCellError("timeout", "The API did not respond in time.")
    if isinstance(exc, requests.exceptions.ConnectionError):
        return ApiColumnCellError(
            "connection_error", "Could not connect to the API host."
        )
    if isinstance(exc, requests.exceptions.HTTPError):
        status_code = _response_status(exc)
        if status_code is None:
            return ApiColumnCellError("http_error", "The API returned an HTTP error.")
        return ApiColumnCellError(
            "http_error", f"The API returned HTTP {status_code}.", status_code
        )
    if isinstance(exc, requests.exceptions.JSONDecodeError):
        return ApiColumnCellError(
            "invalid_json", "The API response was not valid JSON."
        )
    return ApiColumnCellError(
        "request_invalid",
        f"The API request could not be sent ({type(exc).__name__}).",
    )
