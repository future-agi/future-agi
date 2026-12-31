"""Neutral optimiser error messages shared by local and Temporal evaluations."""

from collections.abc import Iterator
from typing import Any

from tfc.utils.safe_traceback import sanitized_exception_traceback

_PROVIDER_MODULES = (
    "anthropic.",
    "azure.core.",
    "botocore.",
    "cohere.",
    "google.api_core.",
    "google.auth.",
    "google.genai.",
    "litellm.",
    "mistralai.",
    "openai.",
)

_PROVIDER_AUTH_ERROR_NAMES = frozenset(
    {
        "AccessDenied",
        "AccessDeniedError",
        "AccessDeniedException",
        "AuthenticationError",
        "PermissionDenied",
        "PermissionDeniedError",
        "Unauthenticated",
        "Unauthorized",
        "UnauthorizedError",
        "UnrecognizedClientException",
    }
)

_PROVIDER_AUTH_ERROR_CODES = frozenset(
    {
        "AccessDenied",
        "AccessDeniedException",
        "AuthFailure",
        "ExpiredToken",
        "ExpiredTokenException",
        "InvalidClientTokenId",
        "InvalidSignatureException",
        "SignatureDoesNotMatch",
        "UnauthorizedOperation",
        "UnrecognizedClientException",
    }
)

_STATUS_CODE_REASONS: dict[int, str] = {
    400: "provider rejected the request",
    401: "provider credentials rejected",
    403: "provider credentials rejected",
    404: "model not available",
    408: "provider request timed out",
    422: "provider rejected the request",
    429: "provider rate limit exceeded",
    500: "provider unavailable",
    502: "provider unavailable",
    503: "provider unavailable",
    504: "provider request timed out",
}

# The packages of the `prompt-opt` extra in pyproject.toml.
_PROMPT_OPT_PACKAGES = frozenset({"gepa", "optuna"})


def missing_prompt_opt_error(package: str) -> ImportError:
    """The error of an optimization method whose optional package is absent."""
    return ImportError(
        f"This optimization method needs the optional `{package}` package, which "
        "is not installed. Install the `prompt-opt` extra (see 'Optional feature "
        "extras' in INSTALLATION.md), or choose another optimization method.",
        name=package,
    )


def is_missing_prompt_opt(exc: ImportError) -> bool:
    """Whether an import failed on a package of the `prompt-opt` extra."""
    return (exc.name or "").partition(".")[0] in _PROMPT_OPT_PACKAGES


def _iter_exception_chain(exc: BaseException) -> Iterator[BaseException]:
    seen: set[int] = set()
    stack: list[BaseException] = [exc]
    while stack and len(seen) < 20:
        current = stack.pop(0)
        if id(current) in seen:
            continue
        seen.add(id(current))
        yield current
        cause = current.__cause__
        context = current.__context__
        if cause is not None:
            stack.append(cause)
        elif context is not None and not current.__suppress_context__:
            stack.append(context)


def _extract_status_code(exc: BaseException) -> int | None:
    """Return an integer HTTP status code attached to ``exc``, if present."""
    for attr in ("status_code", "http_status"):
        value = getattr(exc, attr, None)
        if isinstance(value, int) and not isinstance(value, bool):
            return value

    response = getattr(exc, "response", None)
    if response is not None:
        resp_status = getattr(response, "status_code", None)
        if isinstance(resp_status, int) and not isinstance(resp_status, bool):
            return resp_status
        if isinstance(response, dict):
            metadata = response.get("ResponseMetadata")
            if isinstance(metadata, dict):
                http_code = metadata.get("HTTPStatusCode")
                if isinstance(http_code, int) and not isinstance(http_code, bool):
                    return http_code
    return None


def _extract_provider_error_code(exc: BaseException) -> str | None:
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        error_info = response.get("Error")
        if isinstance(error_info, dict):
            code = error_info.get("Code")
            if isinstance(code, str):
                return code
    return None


def _classify_single_exception(exc: BaseException) -> str | None:
    # Keep importing the Temporal activity module independent of model SDKs.
    import litellm

    if isinstance(exc, (litellm.AuthenticationError, litellm.PermissionDeniedError)):
        return "provider credentials rejected"
    if isinstance(exc, (litellm.Timeout, TimeoutError)):
        return "provider request timed out"
    if isinstance(exc, litellm.RateLimitError):
        return "provider rate limit exceeded"
    if isinstance(exc, litellm.NotFoundError):
        return "model not available"
    if isinstance(
        exc,
        (
            litellm.ServiceUnavailableError,
            litellm.InternalServerError,
            litellm.APIConnectionError,
        ),
    ):
        return "provider unavailable"
    if isinstance(exc, litellm.ContextWindowExceededError):
        return "request exceeded model context limit"
    if isinstance(exc, litellm.ContentPolicyViolationError):
        return "request rejected by provider content policy"
    if isinstance(exc, litellm.UnsupportedParamsError):
        return "model rejected request parameters"
    if isinstance(exc, (litellm.BadRequestError, litellm.UnprocessableEntityError)):
        return "provider rejected the request"
    if isinstance(exc, litellm.BudgetExceededError):
        return "provider budget exceeded"

    module = f"{type(exc).__module__}."
    if module.startswith(("django.", "rest_framework.")):
        return None
    if (
        type(exc).__name__ in _PROVIDER_AUTH_ERROR_NAMES
        and module.startswith(_PROVIDER_MODULES)
    ) or _extract_provider_error_code(exc) in _PROVIDER_AUTH_ERROR_CODES:
        return "provider credentials rejected"

    status_code = _extract_status_code(exc)
    if status_code is not None:
        if status_code in _STATUS_CODE_REASONS:
            return _STATUS_CODE_REASONS[status_code]
        if 500 <= status_code < 600:
            return "provider unavailable"

    if isinstance(exc, (litellm.APIError, litellm.APIResponseValidationError)):
        return "provider request failed"

    return None


def _find_classified_exception(exc: BaseException) -> tuple[BaseException, str | None]:
    for current in _iter_exception_chain(exc):
        reason = _classify_single_exception(current)
        if reason is not None:
            return current, reason
    return exc, None


def classify_provider_error(exc: BaseException) -> str | None:
    """Map a provider exception (or its cause chain) to a fixed neutral reason."""
    _, reason = _find_classified_exception(exc)
    return reason


def neutral_provider_error_reason(
    exc: BaseException, default: str = "unexpected provider error"
) -> str:
    """Return a fixed neutral failure reason, never raw exception text."""
    return classify_provider_error(exc) or default


def error_log_fields(exc: BaseException) -> dict[str, Any]:
    """Keep failure types and status, plus code locations for unexpected errors."""
    target, reason = _find_classified_exception(exc)
    status_code = _extract_status_code(target)
    if status_code is None and target is not exc:
        status_code = _extract_status_code(exc)
    fields: dict[str, Any] = {
        "error_type": type(target).__name__,
        "status_code": status_code,
    }
    if reason is None:
        fields["error_trace"] = sanitized_exception_traceback(exc)
    return fields
