"""Upstream read-only key validation for Model Hub provider API keys.

Probes the provider's lightweight authentication / model-listing endpoint before
persisting a plain API key via ``/model-hub/api-keys/`` so dead or invalid keys
are rejected immediately instead of being saved silently.

Air-gapped or egress-restricted deployments can disable save-time upstream
probing by setting ``VALIDATE_PROVIDER_KEYS_ON_SAVE=false`` (env or Django
setting).

Security invariants:
- Never logs or echoes the submitted API key or raw upstream response bodies.
- Disables HTTP redirects (``allow_redirects=False``) so credentials cannot be
  forwarded to another host.
- Returns fixed, backend-authored error messages on refusal or probe failure.
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from http import HTTPStatus
from typing import Any, cast

import requests
import structlog
from django.conf import settings

from tfc.utils.ssrf_guard import run_before_deadline

logger = structlog.get_logger(__name__)

_PROBE_TIMEOUT_SECONDS = 10
_FALSY_ENV_VALUES = frozenset({"0", "false", "no", "off"})
_TRUTHY_ENV_VALUES = frozenset({"1", "true", "yes", "on"})
_FORBIDDEN_IS_NO_VERDICT = frozenset({"huggingface"})

KEY_REJECTED_MESSAGE = (
    "The provider rejected this API key. "
    "Check that the key is valid and active, then try again."
)
KEY_FORBIDDEN_MESSAGE = (
    "The provider rejected this API key due to insufficient permissions. "
    "Check your key permissions and try again."
)
KEY_MALFORMED_MESSAGE = "API key contains invalid characters."
KEY_PROBE_UNREACHABLE_MESSAGE = (
    "Could not reach the provider to validate this API key. "
    "Please verify your network connection and try again."
)
KEY_PROBE_FAILED_MESSAGE = (
    "Could not validate this API key with the provider. Please try again."
)

# Canonical provider -> (probe_url, auth_mode)
# auth_mode:
#   "bearer"     -> Authorization: Bearer <key>
#   "anthropic"  -> x-api-key: <key>, anthropic-version: 2023-06-01
#   "google"     -> ?key=<key>
#   "deepgram"   -> Authorization: Token <key> (403 = authenticated without project:read)
_PROVIDER_PROBES: dict[str, tuple[str, str]] = {
    "openai": ("https://api.openai.com/v1/models", "bearer"),
    "anthropic": ("https://api.anthropic.com/v1/models", "anthropic"),
    # OpenRouter /models is public; /auth/key actually validates the key.
    "openrouter": ("https://openrouter.ai/api/v1/auth/key", "bearer"),
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/models", "google"),
    "google": ("https://generativelanguage.googleapis.com/v1beta/models", "google"),
    "groq": ("https://api.groq.com/openai/v1/models", "bearer"),
    "mistral": ("https://api.mistral.ai/v1/models", "bearer"),
    "codestral": ("https://api.mistral.ai/v1/models", "bearer"),
    "xai": ("https://api.x.ai/v1/models", "bearer"),
    "cohere": ("https://api.cohere.com/v1/models", "bearer"),
    "cohere_chat": ("https://api.cohere.com/v1/models", "bearer"),
    "deepseek": ("https://api.deepseek.com/models", "bearer"),
    "together_ai": ("https://api.together.xyz/v1/models", "bearer"),
    "together": ("https://api.together.xyz/v1/models", "bearer"),
    "fireworks_ai": ("https://api.fireworks.ai/inference/v1/models", "bearer"),
    "fireworks": ("https://api.fireworks.ai/inference/v1/models", "bearer"),
    "cerebras": ("https://api.cerebras.ai/v1/models", "bearer"),
    "deepinfra": ("https://api.deepinfra.com/v1/openai/models", "bearer"),
    "deepgram": ("https://api.deepgram.com/v1/projects", "deepgram"),
    "huggingface": ("https://huggingface.co/api/whoami-v2", "huggingface"),
    "perplexity": ("https://api.perplexity.ai/orchestrator/v1/models", "perplexity"),
    "vercel": ("https://ai-gateway.vercel.sh/v1/credits", "vercel"),
    "vercel-ai-gateway": ("https://ai-gateway.vercel.sh/v1/credits", "vercel"),
}


_MAX_KEY_CHECKS = 8
_KEY_CHECKS = ThreadPoolExecutor(
    max_workers=_MAX_KEY_CHECKS, thread_name_prefix="provider-key-check"
)
_KEY_CHECK_SLOTS = threading.BoundedSemaphore(_MAX_KEY_CHECKS)


def answer_within(
    seconds: float, get: Callable[..., requests.Response], url: str, **kwargs: Any
) -> requests.Response:
    """Run one provider probe with a hard wall-clock deadline."""
    try:
        response = cast(
            requests.Response,
            run_before_deadline(
                partial(get, url, **kwargs),
                (),
                time.monotonic() + seconds,
                pool=_KEY_CHECKS,
                slots=_KEY_CHECK_SLOTS,
            ),
        )
        return response
    except TimeoutError:
        raise requests.exceptions.Timeout(
            f"no answer about the key within {seconds} seconds"
        ) from None


class ProviderKeyValidationError(ValueError):
    """Raised when a submitted provider API key fails validation."""

    def __init__(self, message: str, *, code: str = "provider_authentication_failed"):
        self.code = code
        super().__init__(message)


def _has_invalid_key_chars(api_key: Any) -> bool:
    if not isinstance(api_key, str):
        return True
    cleaned = api_key.strip()
    if not cleaned:
        return True
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned)


_XAI_KEY_REJECTED_PREFIX = "incorrect api key provided"


def key_rejected_as_bad_request(response: Any) -> bool:
    """Return whether a 400 response explicitly identifies the API key."""
    if getattr(response, "status_code", None) != HTTPStatus.BAD_REQUEST:
        return False
    try:
        body = response.json()
    except (ValueError, TypeError, AttributeError, RecursionError):
        return False
    error = body.get("error") if isinstance(body, dict) else None
    if _xai_key_rejected(response) or _google_key_rejected(response):
        return True
    if isinstance(error, str):
        return error.lower().startswith(_XAI_KEY_REJECTED_PREFIX)
    if not isinstance(error, dict):
        return False
    details = error.get("details")
    if isinstance(details, list) and any(
        isinstance(item, dict) and item.get("reason") == "API_KEY_INVALID"
        for item in details
    ):
        return True
    message = str(error.get("message") or "").lower()
    return "api key not valid" in message or "api_key_invalid" in message


def _xai_key_rejected(response: Any) -> bool:
    if getattr(response, "status_code", None) != HTTPStatus.BAD_REQUEST:
        return False
    try:
        body = response.json()
    except (ValueError, TypeError, AttributeError):
        return False
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, str):
        low = error.lower()
    elif isinstance(error, dict):
        low = str(error.get("message") or "").lower()
    else:
        return False
    return low.startswith(_XAI_KEY_REJECTED_PREFIX) or "invalid api key" in low


def _google_key_rejected(response: Any) -> bool:
    """Detect Google Generative Language API's 400 API_KEY_INVALID payload."""
    if getattr(response, "status_code", None) != HTTPStatus.BAD_REQUEST:
        return False
    try:
        body = response.json()
    except (ValueError, TypeError, AttributeError):
        return False
    if not isinstance(body, dict):
        return False
    err = body.get("error")
    if not isinstance(err, dict):
        return False
    details = err.get("details")
    if isinstance(details, list):
        for item in details:
            if isinstance(item, dict) and item.get("reason") == "API_KEY_INVALID":
                return True
    msg = str(err.get("message") or "").lower()
    return "api key not valid" in msg or "api_key_invalid" in msg


def should_validate_provider_keys_on_save() -> bool:
    """Whether save-time upstream key probing is enabled in this environment.

    Checks ``os.environ["VALIDATE_PROVIDER_KEYS_ON_SAVE"]`` when explicitly set
    (supporting ``false``/``0``/``no``/``off`` for air-gapped installs), then
    ``settings.VALIDATE_PROVIDER_KEYS_ON_SAVE``, defaulting to ``True`` outside
    tests.
    """
    raw_env = os.getenv("VALIDATE_PROVIDER_KEYS_ON_SAVE")
    if raw_env is not None and raw_env.strip() != "":
        normalized = raw_env.strip().lower()
        if normalized in _FALSY_ENV_VALUES:
            return False
        if normalized in _TRUTHY_ENV_VALUES:
            return True

    explicit_setting = getattr(settings, "VALIDATE_PROVIDER_KEYS_ON_SAVE", None)
    if explicit_setting is not None:
        return bool(explicit_setting)

    return not bool(getattr(settings, "TESTING", False))


KEY_VERIFICATION_VERIFIED = "verified"
KEY_VERIFICATION_NOT_VERIFIED = "not_verified"


def validate_provider_api_key(provider: str | None, api_key: str | None) -> str:
    """Validate a plain provider API key against the provider's read-only endpoint.

    Returns ``"verified"`` when the upstream probe succeeded, or
    ``"not_verified"`` when save-time validation is disabled or the provider
    does not have a read-only probe endpoint.

    Raises ``ProviderKeyValidationError`` if the key is malformed, rejected by
    the provider (401/403/Google API_KEY_INVALID), or cannot be validated.
    """
    if not isinstance(api_key, str) or _has_invalid_key_chars(api_key):
        raise ProviderKeyValidationError(KEY_MALFORMED_MESSAGE, code="invalid_api_key")

    if not should_validate_provider_keys_on_save():
        return KEY_VERIFICATION_NOT_VERIFIED

    canonical = (provider or "").strip().lower()
    spec = _PROVIDER_PROBES.get(canonical)
    if spec is None:
        return KEY_VERIFICATION_NOT_VERIFIED

    url, auth_mode = spec
    secret = api_key.strip()
    headers: dict[str, str] = {}
    params: dict[str, str] | None = None
    if auth_mode == "bearer":
        headers["Authorization"] = f"Bearer {secret}"
    elif auth_mode == "anthropic":
        headers["x-api-key"] = secret
        headers["anthropic-version"] = "2023-06-01"
    elif auth_mode == "google":
        headers["x-goog-api-key"] = secret
    elif auth_mode == "deepgram":
        headers["Authorization"] = f"Token {secret}"
    elif auth_mode in ("huggingface", "perplexity", "vercel"):
        headers["Authorization"] = f"Bearer {secret}"

    try:
        response = answer_within(
            _PROBE_TIMEOUT_SECONDS,
            requests.get,
            url,
            headers=headers or None,
            params=params,
            timeout=_PROBE_TIMEOUT_SECONDS,
            allow_redirects=False,
        )
    except requests.exceptions.RequestException as exc:
        logger.warning(
            "provider_key_probe_network_error",
            provider=canonical,
            error_type=type(exc).__name__,
        )
        # Allow saving when the upstream provider is temporarily unreachable,
        # marking the key explicitly as "not_verified" instead of failing 400.
        return KEY_VERIFICATION_NOT_VERIFIED

    status_code = getattr(response, "status_code", 0)
    if 200 <= status_code < 300:
        return KEY_VERIFICATION_VERIFIED
    if (
        auth_mode in ("deepgram", "perplexity", "vercel")
        and status_code == HTTPStatus.FORBIDDEN
    ):
        # Deepgram returns 403 when the key is valid but lacks project:read scope.
        return KEY_VERIFICATION_VERIFIED
    if status_code == HTTPStatus.UNAUTHORIZED or key_rejected_as_bad_request(response):
        logger.info(
            "provider_key_probe_rejected",
            provider=canonical,
            status_code=status_code,
        )
        raise ProviderKeyValidationError(
            KEY_REJECTED_MESSAGE, code="provider_authentication_failed"
        )
    if status_code == HTTPStatus.FORBIDDEN:
        if canonical in _FORBIDDEN_IS_NO_VERDICT:
            logger.info(
                "provider_key_probe_forbidden",
                provider=canonical,
                status_code=status_code,
            )
            return KEY_VERIFICATION_NOT_VERIFIED
        raise ProviderKeyValidationError(
            KEY_FORBIDDEN_MESSAGE, code="provider_authentication_failed"
        )

    logger.warning(
        "provider_key_probe_unexpected_status",
        provider=canonical,
        status_code=status_code,
    )
    return KEY_VERIFICATION_NOT_VERIFIED


# Native Model Hub providers whose saved key is used to list the provider's
# own model catalog. The listing reuses the probe's endpoint and
# auth header, so the key only ever goes to the provider's fixed host.
_MODEL_LISTING_PROVIDERS = frozenset({"openai", "anthropic", "gemini", "google"})
# Upper bound on how many ids one listing stores, and on each id's length.
_MAX_LISTED_MODELS = 2000
_MAX_MODEL_ID_LENGTH = 256


class ProviderModelListingError(RuntimeError):
    """The provider's model listing failed; the message never carries the key."""


def supports_provider_model_listing(provider: str | None) -> bool:
    return (provider or "").strip().lower() in _MODEL_LISTING_PROVIDERS


def _listed_model_ids(auth_mode: str, body: Any) -> list[str]:
    if not isinstance(body, dict):
        raise ProviderModelListingError("Provider model listing was not a JSON object.")
    ids: list[str] = []
    if auth_mode == "google":
        for item in body.get("models") or []:
            name = item.get("name") if isinstance(item, dict) else None
            if isinstance(name, str) and name.startswith("models/"):
                name = name[len("models/") :]
            if isinstance(name, str):
                ids.append(name)
    else:
        for item in body.get("data") or []:
            model_id = item.get("id") if isinstance(item, dict) else None
            if isinstance(model_id, str):
                ids.append(model_id)
    return ids


def _cleaned_model_ids(ids: list[str]) -> list[str]:
    cleaned: list[str] = []
    seen: set[str] = set()
    for model_id in ids:
        model_id = model_id.strip()
        if not model_id or len(model_id) > _MAX_MODEL_ID_LENGTH or model_id in seen:
            continue
        if len(cleaned) >= _MAX_LISTED_MODELS:
            # A cut-down list is not the catalog: never store one.
            raise ProviderModelListingError("Provider model listing is too long.")
        seen.add(model_id)
        cleaned.append(model_id)
    return cleaned


def list_provider_models(provider: str | None, api_key: str | None) -> list[str]:
    """List the model ids a native OpenAI, Anthropic or Google key can use.

    Returns ``[]`` when listing does not apply: the provider has no listing
    here, the key is unusable, or save-time upstream calls are disabled
    (``VALIDATE_PROVIDER_KEYS_ON_SAVE``; off in tests and air-gapped
    installs). Raises ``ProviderModelListingError`` when the provider call
    fails, so a caller never mistakes a failure for an empty catalog.
    """
    canonical = (provider or "").strip().lower()
    if canonical not in _MODEL_LISTING_PROVIDERS:
        return []
    if not isinstance(api_key, str) or _has_invalid_key_chars(api_key):
        return []
    if not should_validate_provider_keys_on_save():
        return []

    url, auth_mode = _PROVIDER_PROBES[canonical]
    secret = api_key.strip()
    headers: dict[str, str] = {}
    params: dict[str, str] = {}
    if auth_mode == "bearer":
        headers["Authorization"] = f"Bearer {secret}"
    elif auth_mode == "anthropic":
        headers["x-api-key"] = secret
        headers["anthropic-version"] = "2023-06-01"
        params["limit"] = "1000"
    elif auth_mode == "google":
        headers["x-goog-api-key"] = secret
        params["pageSize"] = "1000"

    ids: list[str] = []
    for _ in range(_MAX_LISTING_PAGES):
        body = _listing_page(url, headers, params)
        ids.extend(_listed_model_ids(auth_mode, body))
        next_query = _next_page_query(auth_mode, body)
        if next_query is None:
            return _cleaned_model_ids(ids)
        if not next_query:
            break
        params = {**params, **next_query}
    # More pages than were read: a partial catalog is never stored, so the
    # caller keeps what it had.
    raise ProviderModelListingError("Provider model listing has more pages.")


# How many pages of one model listing are read before it counts as partial.
_MAX_LISTING_PAGES = 20


def _listing_page(url: str, headers: dict[str, str], params: dict[str, str]) -> Any:
    try:
        response = requests.get(
            url,
            headers=headers,
            params=params or None,
            timeout=_PROBE_TIMEOUT_SECONDS,
            allow_redirects=False,
        )
    except requests.exceptions.RequestException as exc:
        raise ProviderModelListingError(
            f"Provider model listing failed ({type(exc).__name__})."
        ) from None
    status_code = getattr(response, "status_code", 0)
    if not 200 <= status_code < 300:
        raise ProviderModelListingError(
            f"Provider model listing answered HTTP {status_code}."
        )
    try:
        return response.json()
    except ValueError:
        raise ProviderModelListingError(
            "Provider model listing was not valid JSON."
        ) from None


def _next_page_query(auth_mode: str, body: Any) -> dict[str, str] | None:
    """None on the last page; the next page's query, or {} when the
    provider says there is more but gives no way to ask for it."""
    if auth_mode == "google":
        token = body.get("nextPageToken")
        return {"pageToken": token} if isinstance(token, str) and token else None
    if body.get("has_more") is not True:
        return None
    cursor = body.get("last_id")
    param = "after_id" if auth_mode == "anthropic" else "after"
    return {param: cursor} if isinstance(cursor, str) and cursor else {}
