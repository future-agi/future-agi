"""What a person is told when the AI model fails.

The text of a provider's error names its address, on Vertex with the operator's cloud
project in it, and says nothing a customer can act on. It belongs in the log. What the
person reads says what kind of failure it was, and what helps.
"""

from __future__ import annotations

from typing import Any

import httpx

from agentic_eval.core.llm.completion_result import (
    _SECRET_PATTERNS,
    ProviderRequestRefusalError,
)
from ee.falcon_ai.llm_client import (
    ClaudeReplyError,
    EmptyStreamError,
    ModelStreamError,
)
from ee.licensing.activation_client import ManagedServiceError
from tfc.utils.redaction import redact_credential_urls

KEY_REFUSED = "The AI model refused Falcon's key. Ask your administrator to check it."
NO_LICENSE = (
    "This installation has no license for Falcon's AI model. Ask your administrator."
)
NO_CREDIT = (
    "The account behind Falcon's AI model has no credit left. Ask your administrator."
)
NOT_FOUND = (
    "The AI model that Falcon is set to use was not found. Ask your administrator to "
    "check its name."
)
REFUSED = "The AI model refused this request. Try it in other words or in a new chat."
BUSY = "The AI model is busy right now. Wait a minute, then ask again."
TIMED_OUT = "The AI model took too long to answer. Please ask again."
OUTAGE = "The AI model can't be reached right now. Please ask again in a few minutes."
BROKE_OFF = "The AI model stopped in the middle of its answer. Please ask again."
OTHER = "The AI model couldn't answer. Please ask again."
# No error, but no answer either.
DECLINED = "The AI model declined to answer this. Try to ask in other words."
NO_ANSWER = "The AI model sent no answer. Please ask again."
NO_ROOM = (
    "The AI model reached the maximum length before it wrote an answer. Ask for less "
    "at once."
)

_STATUS = {
    400: REFUSED,
    401: KEY_REFUSED,
    402: NO_CREDIT,
    403: KEY_REFUSED,
    404: NOT_FOUND,
    408: TIMED_OUT,
    409: BUSY,
    413: REFUSED,
    422: REFUSED,
    429: BUSY,
    504: TIMED_OUT,
    529: BUSY,
}
# Codes of our gateway's client, types of the Claude API, and codes of Amazon Bedrock.
_CODES = {
    "GATEWAY_UNAUTHORIZED": KEY_REFUSED,
    "GATEWAY_UNCONFIGURED": KEY_REFUSED,
    "TOKEN_EXPIRED": BUSY,  # The next call signs in again.
    "ACTIVATION_FAILED": NO_LICENSE,
    "NO_ENTERPRISE_LICENSE": NO_LICENSE,
    "FEATURE_DENIED": NO_LICENSE,
    "RATE_LIMITED": BUSY,
    "GATEWAY_TIMEOUT": TIMED_OUT,
    "GATEWAY_UNREACHABLE": OUTAGE,
    "SERVICE_ERROR": OUTAGE,
    "INCOMPLETE_STREAM": BROKE_OFF,
    "overloaded_error": BUSY,
    "rate_limit_error": BUSY,
    "api_error": OUTAGE,
    "timeout_error": TIMED_OUT,
    "authentication_error": KEY_REFUSED,
    "permission_error": KEY_REFUSED,
    "billing_error": NO_CREDIT,
    "not_found_error": NOT_FOUND,
    "invalid_request_error": REFUSED,
    "request_too_large": REFUSED,
    "AccessDeniedException": KEY_REFUSED,
    "UnrecognizedClientException": KEY_REFUSED,
    "InvalidSignatureException": KEY_REFUSED,
    "ExpiredTokenException": KEY_REFUSED,
    "ResourceNotFoundException": NOT_FOUND,
    "ValidationException": REFUSED,
    "ThrottlingException": BUSY,
    "ServiceQuotaExceededException": BUSY,
    "ModelNotReadyException": BUSY,
    "ModelTimeoutException": TIMED_OUT,
    "ServiceUnavailableException": OUTAGE,
    "InternalServerException": OUTAGE,
    "ModelStreamErrorException": BROKE_OFF,
}
# In a stream Amazon writes its codes with a small first letter.
_CODES |= {code[0].lower() + code[1:]: text for code, text in _CODES.items()}
# Errors of libraries that this module does not import only to name them.
_CLASSES = {
    "NoCredentialsError": KEY_REFUSED,
    "PartialCredentialsError": KEY_REFUSED,
    "RefreshError": KEY_REFUSED,
    "EndpointConnectionError": OUTAGE,
    "ConnectTimeoutError": OUTAGE,
    "ReadTimeoutError": TIMED_OUT,
}
# Some providers send the same status for a busy model and for an empty account, and
# for a bad request and a bad key.
_BODIES = {
    "insufficient_quota": NO_CREDIT,
    "credit balance is too low": NO_CREDIT,
    "api key not valid": KEY_REFUSED,
}


def _body(exc: httpx.HTTPStatusError) -> str:
    try:
        return exc.response.text[:5000].lower()
    except (httpx.StreamError, UnicodeError):
        return ""  # It was not read before the stream closed.


def _kind(exc: BaseException) -> str | None:
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        if 400 <= status < 500:
            body = _body(exc)
            for words, text in _BODIES.items():
                if words in body:
                    return text
        return _STATUS.get(status) or (OUTAGE if status >= 500 else OTHER)
    if isinstance(exc, ManagedServiceError):
        return _CODES.get(str(exc.code), OTHER)
    if isinstance(exc, ModelStreamError):
        return next(
            (
                known
                for code in exc.codes
                if (known := _STATUS.get(code) or _CODES.get(str(code)))
            ),
            BROKE_OFF,
        )
    if isinstance(exc, httpx.TimeoutException | TimeoutError):
        return TIMED_OUT
    if isinstance(exc, httpx.ReadError | httpx.RemoteProtocolError | EmptyStreamError):
        return BROKE_OFF
    if isinstance(exc, httpx.TransportError):
        return OUTAGE
    response: Any = getattr(exc, "response", None)
    if isinstance(response, dict):  # An error of Amazon's client.
        return _CODES.get(str((response.get("Error") or {}).get("Code")))
    return _CLASSES.get(type(exc).__name__)


def model_error_text(exc: BaseException) -> str:
    """The sentence for an error of a model call. Never a part of the error's text."""
    if isinstance(exc, ProviderRequestRefusalError):
        return str(exc)  # Written by us, for the person.
    cause = exc.__cause__
    if text := _kind(exc) or (_kind(cause) if cause is not None else None):
        return text
    if isinstance(exc, ClaudeReplyError):
        # "overloaded_error: Overloaded", or our own words for a stream that ended.
        return _CODES.get(str(exc).partition(":")[0], BROKE_OFF)
    return OTHER


def text_for_log(text: str) -> str:
    """The text of a provider's error without the keys it may repeat."""
    for pattern, hidden in _SECRET_PATTERNS:
        text = pattern.sub(hidden, text)
    return redact_credential_urls(text)
