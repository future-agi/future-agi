"""Safe provider-error classification for prompt execution."""

from __future__ import annotations


def _iter_exception_chain(error: BaseException | None):
    """Yield ``error`` followed by its ``__cause__`` / ``__context__`` chain."""
    seen: set[int] = set()
    current = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = getattr(current, "__cause__", None) or getattr(
            current, "__context__", None
        )


def _classify_single_provider_error(error: BaseException) -> str | None:
    """Classify a single exception instance into safe backend-authored copy."""
    from agentic_eval.core_evals.run_prompt.litellm_models import (
        InvalidCustomModelKeyError,
        InvalidProviderKeyError,
        MissingProviderKeyError,
        UnavailableModelError,
        unavailable_model_message,
    )

    if isinstance(error, MissingProviderKeyError):
        return getattr(error, "user_message", None) or (
            "No API key is configured for this model provider. "
            "Add your key in Settings -> AI providers or AI Gateway -> Providers."
        )
    if isinstance(error, (InvalidProviderKeyError, InvalidCustomModelKeyError)):
        return getattr(error, "user_message", None) or (
            "The saved credentials for this provider are invalid. "
            "Update your key in Settings -> AI providers or AI Gateway -> Providers."
        )
    if isinstance(error, UnavailableModelError):
        return str(unavailable_model_message(getattr(error, "model_name", None)))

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


def classify_safe_provider_error(error: BaseException | None) -> str | None:
    """Return fixed, backend-authored copy for known typed provider/key errors.

    Walks ``__cause__`` / ``__context__`` so wrappers (such as
    ``litellm_response`` re-raising ``Exception(concise) from e``) still
    surface actionable provider guidance instead of generic failure copy.

    Never echoes raw provider bodies, URLs, keys, or arbitrary internal
    exceptions (ValueError, RuntimeError, OperationalError, etc.).
    """
    for candidate in _iter_exception_chain(error):
        classified = _classify_single_provider_error(candidate)
        if classified is not None:
            return classified
    return None


def safe_prompt_run_error(error: BaseException | None) -> str:
    """Always return safe, backend-authored error copy for a failed prompt run.

    Never falls back to raw ``str(error)`` so internal traces, URLs, credentials,
    or arbitrary upstream payloads are never surfaced to callers.
    """
    classified = classify_safe_provider_error(error)
    if classified is not None:
        return classified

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
