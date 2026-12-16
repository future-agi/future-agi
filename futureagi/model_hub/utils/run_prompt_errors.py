"""Public error messages for run-prompt execution."""

import re
from http import HTTPStatus

from tfc.utils import ssrf_guard as _ssrf_guard_mod


def _fallback_endpoint_status_message(code: int) -> str:
    try:
        phrase = HTTPStatus(code).phrase
        return f"Model endpoint returned HTTP {code} {phrase}."
    except ValueError:
        return f"Model endpoint returned HTTP {code}."


ENDPOINT_ERROR_MESSAGES: dict[str, str] = getattr(
    _ssrf_guard_mod, "ENDPOINT_ERROR_MESSAGES", {}
)
endpoint_status_message = getattr(
    _ssrf_guard_mod, "endpoint_status_message", _fallback_endpoint_status_message
)

# The guard's fixed copy for a failed call to a tenant's model endpoint. It
# names no host, address or response text and is written to be shown to the
# tenant; litellm_response re-raises an endpoint failure as a plain Exception
# whose text is exactly one of these strings. The status copy names only the
# HTTP code and its standard phrase; it is listed for every code from 400 to
# 999, since the endpoint clients accept any three-digit status.
_ENDPOINT_ERROR_COPY = frozenset(ENDPOINT_ERROR_MESSAGES.values()) | frozenset(
    endpoint_status_message(code) for code in range(400, 1000)
)

# A provider "custom" model's endpoint is called by CustomModelHandler, which
# puts one of two fixed prefixes before that copy; litellm_response passes the
# text on unchanged. The timeout's whole seconds are the only variable part.
_CUSTOM_MODEL_PREFIXED_COPY = re.compile(
    r"(?:Custom model API request failed: "
    r"|Custom model request timed out after [0-9]+ seconds: )"
    r"(?P<copy>.*)",
    re.DOTALL,
)


class RunPromptValidationError(ValueError):
    """User input rejected by a local template/media check, never by I/O."""


def _is_endpoint_copy(message):
    """The whole text is one fixed copy, alone or after one fixed prefix."""
    if not isinstance(message, str):
        return False
    if message in _ENDPOINT_ERROR_COPY:
        return True
    prefixed = _CUSTOM_MODEL_PREFIXED_COPY.fullmatch(message)
    return prefixed is not None and prefixed.group("copy") in _ENDPOINT_ERROR_COPY


def _iter_exception_chain(error):
    """Yield ``error`` followed by its ``__cause__`` / ``__context__`` chain."""
    seen = set()
    current = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = getattr(current, "__cause__", None) or getattr(
            current, "__context__", None
        )


def _classify_single_provider_error(error):
    """Classify a single exception instance into safe backend-authored copy."""
    from agentic_eval.core_evals.run_prompt.litellm_models import (
        InvalidCustomModelKeyError,
        InvalidProviderKeyError,
        MissingProviderKeyError,
        UnavailableModelError,
        provider_key_error_message,
        unavailable_model_message,
    )

    try:
        from model_hub.services.model_route import ModelRouteError
    except ImportError:
        ModelRouteError = None

    if isinstance(
        error,
        (MissingProviderKeyError, InvalidProviderKeyError, InvalidCustomModelKeyError),
    ):
        return provider_key_error_message(error)
    if isinstance(error, UnavailableModelError):
        return unavailable_model_message(getattr(error, "model_name", None))
    if ModelRouteError is not None and isinstance(error, ModelRouteError):
        return error.message

    try:
        import litellm
    except ImportError:
        return None

    auth_err = getattr(litellm, "AuthenticationError", None)
    if auth_err is not None and isinstance(error, auth_err):
        return (
            "The model provider rejected the API key. "
            "Verify your key in Settings -> AI providers or AI Gateway -> Providers."
        )

    perm_err = getattr(litellm, "PermissionDeniedError", None)
    if perm_err is not None and isinstance(error, perm_err):
        return (
            "Your provider key does not have access to this model. "
            "Check your provider account permissions or choose another model."
        )

    rate_err = getattr(litellm, "RateLimitError", None)
    if rate_err is not None and isinstance(error, rate_err):
        return (
            "The model provider rate limit or quota was exceeded. "
            "Wait a moment and retry, or check your provider billing."
        )

    ctx_err = getattr(litellm, "ContextWindowExceededError", None)
    if ctx_err is not None and isinstance(error, ctx_err):
        return (
            "The prompt exceeded the model's context length limit. "
            "Shorten the prompt or choose a model with a larger context window."
        )

    not_found_err = getattr(litellm, "NotFoundError", None)
    if not_found_err is not None and isinstance(error, not_found_err):
        return (
            "The selected model was not found or has been retired by the provider. "
            "Please select a current model from the model picker."
        )

    bad_req_err = getattr(litellm, "BadRequestError", None)
    if bad_req_err is not None and isinstance(error, bad_req_err):
        raw_lower = str(error).lower()
        if any(
            token in raw_lower
            for token in (
                "deprecated",
                "retired",
                "no longer available",
                "not a valid model",
                "model_not_found",
                "model not found",
            )
        ):
            return (
                "The selected model has been deprecated or retired by the provider. "
                "Please select a current model from the model picker."
            )

    return None


SAFE_PROMPT_RUN_GENERIC_ERROR = (
    "The prompt run failed due to an unexpected error. Please try again."
)
SAFE_PROMPT_RUN_STALE_ERROR = (
    "The prompt run timed out or was interrupted before completing. Please retry."
)
SAFE_PROMPT_RUN_TIMEOUT_ERROR = (
    "The model provider timed out while generating a response. Please retry."
)


def classify_safe_provider_error(error):
    """Return fixed, backend-authored copy for known typed provider/key errors.

    Walks ``__cause__`` / ``__context__`` so wrappers (such as
    ``litellm_response`` and ``LLMHandler`` re-raising ``Exception(concise)
    from e``) still surface the safe provider guidance instead of falling back
    to generic ``"Failed to run prompt"``.

    Never echoes raw provider bodies, URLs, keys, or arbitrary internal
    exceptions (ValueError, RuntimeError, OperationalError, etc.) so privacy
    invariants stay intact while giving users actionable guidance on auth,
    quota, context-length, or retired-model failures.
    """
    for candidate in _iter_exception_chain(error):
        classified = _classify_single_provider_error(candidate)
        if classified is not None:
            return classified
    return None


def get_run_prompt_error_message(error, *, phase=None):
    # Both provenance and phase must be known. In particular, a provider's
    # ValueError (or a validation-shaped message) is not safe to expose.
    if phase == "local_validation" and isinstance(error, RunPromptValidationError):
        return str(error)
    # Endpoint copy passes only when the whole text equals one of the fixed
    # strings, alone or after one of CustomModelHandler's fixed prefixes;
    # copy with anything added to it is not trusted.
    try:
        message = str(error)
    except (ValueError, TypeError, AttributeError, RuntimeError):
        message = None
    if _is_endpoint_copy(message):
        return message
    typed_copy = classify_safe_provider_error(error)
    if typed_copy is not None:
        return typed_copy
    return "Unable to run prompt. Please try again or contact support if the problem persists."


def safe_prompt_run_error(error: BaseException | None) -> str:
    """Always return safe, backend-authored error copy for a failed prompt run.

    Never falls back to raw ``str(error)`` so internal traces, URLs, credentials,
    or arbitrary upstream payloads are never surfaced to callers.
    """
    try:
        message = str(error)
    except (ValueError, TypeError, AttributeError, RuntimeError):
        message = None
    if message is not None and _is_endpoint_copy(message):
        return message

    classified: str | None = classify_safe_provider_error(error)
    if classified is not None:
        return str(classified)

    timeout_types: list[type[BaseException]] = [TimeoutError]
    try:
        import litellm

        litellm_timeout = getattr(litellm, "Timeout", None)
        if isinstance(litellm_timeout, type) and issubclass(
            litellm_timeout, BaseException
        ):
            timeout_types.append(litellm_timeout)
    except ImportError:
        pass
    try:
        import httpx

        timeout_types.append(httpx.TimeoutException)
    except ImportError:
        pass

    timeout_tuple = tuple(timeout_types)
    for candidate in _iter_exception_chain(error):
        if isinstance(candidate, timeout_tuple):
            return SAFE_PROMPT_RUN_TIMEOUT_ERROR

    return SAFE_PROMPT_RUN_GENERIC_ERROR
