"""Managed AI activation client for self-hosted EE instances.

Handles the activation exchange only when a license key is configured:
sends instance_id + license proof to the FutureAGI activation service and
receives a short-lived service token for managed AI (Turing, Falcon, Protect).

Token lifecycle:
- On first managed-service request: activate and cache token
- Before expiry: refresh token automatically
- On failure: return typed error, never block startup
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import threading
import time
from collections.abc import AsyncGenerator, Callable
from contextlib import aclosing
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING, Any

import structlog

try:
    from agentic_eval.core.utils.paid_dispatch import mark_paid_dispatch
except ImportError:

    def mark_paid_dispatch() -> None:
        return None


from ee.licensing.validator import compute_activation_proof, hash_key

if TYPE_CHECKING:
    import httpx

logger = structlog.get_logger(__name__)

REFRESH_MARGIN_SECONDS = 300  # Refresh 5 min before expiry
MANAGED_STREAM_TIMEOUT_SECONDS = 300.0
# The longest Retry-After an evaluation waits out before its one retry: a
# gateway request window (60 s) plus the second its sliding window takes to
# release the previous window's count. A longer hint (a quota, a provider
# back-off) fails the evaluation at once: a retry sooner than the hint lands in
# the window that refused it and spends the recovery on a second refusal.
MAX_RETRY_AFTER_SECONDS = 61.0

_LICENSE_REFUSALS = {
    "invalid_license": "License key not recognized. Check the key and activation URL.",
    "license_inactive": "License is inactive. Check the license status.",
    "license_expired": "License has expired. Renew the license.",
    "instance_limit": "License instance limit reached. Check the registered instances.",
}


@dataclass
class ServiceToken:
    access_token: str
    gateway_url: str
    expires_at: float
    allowed_services: list[str]
    allowed_models: list[str]
    scope: str
    # The licensed FA organization when the activation response names one.
    organization_id: str | None = None
    activation_config: tuple[str, str] | None = field(
        default=None, repr=False, compare=False
    )
    heartbeat_secret: str | None = field(default=None, repr=False, compare=False)

    @property
    def refresh_due(self) -> bool:
        return time.time() >= self.expires_at - REFRESH_MARGIN_SECONDS

    @property
    def is_expired(self) -> bool:
        return time.time() >= self.expires_at


@dataclass(frozen=True)
class _ActivationFailure:
    config: tuple[str, str]  # endpoint and key hash, never the key
    detail: str
    retry_at: float
    backoff: int
    temporary: bool = False


@dataclass
class _ActivationState:
    last: _ActivationFailure | None = None  # Remote history for the next retry.
    lookup_detail: str | None = None  # Result of this lookup, under the token lock.
    # Whether that result was an outage and not a refusal.
    lookup_temporary: bool = False


_lock = threading.RLock()
_cached_token: ServiceToken | None = None
_failure_state = _ActivationState()


def get_activation_url() -> str:
    return (
        os.getenv(
            "FUTURE_AGI_LICENSE_URL",
            "https://api.futureagi.com",
        ).rstrip("/")
        + "/v1/self-hosted/activations"
    )


def licensed_organization_id() -> str | None:
    """The licensed FA organization from the live cached token, or None.

    None without a configured license key, a live cached token or an
    organization claim. Never activates or sends.
    """
    token = cached_service_token()
    return token.organization_id if token is not None else None


def _valid_service_id(value) -> bool:
    """The gateway's internal-service id shape (validServiceID): 1-128 ASCII
    letters or digits, with - and _ allowed after the first character."""
    if not isinstance(value, str) or not value or len(value) > 128:
        return False
    return all(
        (char.isascii() and char.isalnum()) or (index > 0 and char in "-_")
        for index, char in enumerate(value)
    )


def _organization_claim(data: dict) -> str | None:
    """The activation response's organization_id; an invalid one is absent."""
    value = data.get("organization_id")
    if value is None:
        return None
    if isinstance(value, str) and _valid_service_id(value):
        return value
    # Never log the value itself.
    logger.warning(
        "activation_organization_id_invalid", value_type=type(value).__name__
    )
    return None


def get_service_token() -> ServiceToken | None:
    global _cached_token

    # Check before the cache: removing a key must also stop gateway access.
    require_configured_license_key()

    with _lock:
        if (
            _cached_token
            and not _cached_token.refresh_due
            and (
                _cached_token.activation_config is None
                or _cached_token.activation_config == _activation_config()
            )
        ):
            return _cached_token

        _cached_token = _activate()
        return _cached_token


def cached_service_token() -> ServiceToken | None:
    """The live cached token, or None without one or a configured license key.

    Never activates or sends: the token is refreshed by get_service_token's
    callers, as before. A token cached under a different activation config
    (license key or URL) does not count.
    """
    license_key = _get_configured_license_key()
    if not license_key or not license_key.strip():
        return None
    with _lock:
        return _unexpired_cached_token(_activation_config())


def _unexpired_cached_token(config: tuple[str, str]) -> ServiceToken | None:
    if (
        _cached_token
        and (
            _cached_token.activation_config is None
            or _cached_token.activation_config == config
        )
        and not _cached_token.is_expired
    ):
        return _cached_token
    return None


def get_heartbeat_secret() -> bytes | None:
    """Return the per-instance heartbeat secret from a live cached token, if any."""
    token = cached_service_token()
    if token is not None and token.heartbeat_secret:
        return token.heartbeat_secret.encode("utf-8")
    return None


def invalidate_token() -> None:
    global _cached_token
    with _lock:
        _cached_token = None


def _refusal_detail(response: httpx.Response) -> str:
    status = response.status_code
    detail = f"License activation failed (HTTP {status})"
    if status == 429:
        return "License activation is rate limited"
    if status in (401, 403):
        try:
            body = response.json()
        except ValueError:
            body = None
        reason = body.get("error") if isinstance(body, dict) else None
        if isinstance(reason, str):
            detail = _LICENSE_REFUSALS.get(reason, detail)
    return detail


def _activate() -> ServiceToken | None:
    """Called under the token lock so only one caller retries an expired window."""
    # Outside the broad transport exception handler so this typed denial is
    # not converted to ACTIVATION_FAILED, and before any DB/instance lookup.
    require_configured_license_key()
    config = _activation_config()
    url, _ = config
    previous = _failure_state.last
    if previous and previous.config != config:
        _failure_state.last = None
        previous = None
    if previous and time.monotonic() < previous.retry_at:
        _failure_state.lookup_detail = previous.detail
        _failure_state.lookup_temporary = previous.temporary
        return _unexpired_cached_token(config)

    try:
        from tfc.deployment_telemetry.config import get_version
        from tfc.deployment_telemetry.state import get_or_create_telemetry_state

        state = get_or_create_telemetry_state()
        instance_id = str(state.instance_id)
        version = get_version()
    except Exception as exc:  # noqa: BLE001 - best-effort: activation is retried later
        # No remote attempt: a worker may retry now with the same refusal history.
        _failure_state.lookup_detail = "Could not prepare license activation"
        _failure_state.lookup_temporary = True
        logger.error("activation_preparation_failed", error_type=type(exc).__name__)
        return _unexpired_cached_token(config)

    # The instance lookup can wait on a row lock; check again right before
    # the POST so a key removed meanwhile sends nothing.
    license_key = require_configured_license_key()
    key_hash = hash_key(license_key)
    config = (url, key_hash)
    # The control plane refuses the stored hash as a credential: it takes the
    # raw key over TLS, hashes it for the lookup, and checks a fresh proof.
    ts = int(time.time())
    payload = {
        "instance_id": instance_id,
        "version": version,
        "license_key": license_key,
        "activation_timestamp": ts,
        "activation_proof": compute_activation_proof(license_key, instance_id, ts),
    }

    retry_after = None
    status = None
    try:
        post_fn: Callable[..., Any]
        try:
            from tracer.services.background_transport import httpx_post

            post_fn = httpx_post
        except ImportError:
            import httpx

            post_fn = httpx.post

        response = post_fn(url, json=payload, timeout=10.0)
        status = response.status_code
        if status == 200:
            token = _parse_service_token(response.json(), config)
            if token is not None:
                _failure_state.last = None
                _failure_state.lookup_detail = None
                return token
            detail = "Activation returned no service token"
        else:
            detail = _refusal_detail(response)
            if status == 429:
                retry_after = parse_retry_after(response.headers.get("Retry-After"))
    except Exception:  # noqa: BLE001 - external call; any failure backs off below
        detail = "Could not complete license activation"

    backoff = 60
    if previous and status in (401, 403, 429):
        backoff = min(3600, 2 * previous.backoff)
    delay = backoff if retry_after is None else retry_after
    retry_at = time.monotonic() + delay
    # No answer, a rate limit or a server error. Any other answer is a refusal.
    temporary = status is None or status == 429 or status >= 500
    _failure_state.last = _ActivationFailure(
        config, detail, retry_at, backoff, temporary
    )
    _failure_state.lookup_detail = detail
    _failure_state.lookup_temporary = temporary
    logger.error(
        "activation_failed", status_code=status, detail=detail, retry_after=delay
    )
    # Only an explicit license refusal invalidates a still-valid token.
    if status in (401, 403):
        return None
    return _unexpired_cached_token(config)


def _parse_service_token(data: dict, config: tuple[str, str]) -> ServiceToken | None:
    access_token = data.get("access_token")
    if not access_token:
        return None

    raw_hb_secret = data.get("heartbeat_secret")
    hb_secret = (
        raw_hb_secret.strip()
        if isinstance(raw_hb_secret, str) and raw_hb_secret.strip()
        else None
    )
    return ServiceToken(
        access_token=access_token,
        gateway_url=data.get("gateway_url", "https://gateway.futureagi.com"),
        expires_at=time.time() + data.get("expires_in", 3600),
        allowed_services=data.get("allowed_services", []),
        allowed_models=data.get("allowed_models", []),
        scope=data.get("scope", "oss"),
        organization_id=_organization_claim(data),
        activation_config=config,
        heartbeat_secret=hb_secret,
    )


def parse_retry_after(value: str | None) -> float | None:
    """Seconds named by a Retry-After header (delta-seconds or an HTTP date).

    The value is kept as sent, floored at zero. The retry policy bounds the
    wait, and must tell a window it can wait out from one it cannot: clamping
    here made an hour-long hint look like a 30 s one.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        delay = float(value)
    except ValueError:
        try:
            delay = parsedate_to_datetime(value).timestamp() - time.time()
        except (ValueError, TypeError, OverflowError):
            return None
    if not math.isfinite(delay):
        return None
    return max(0.0, delay)


def _raise_for_managed_status(
    status_code: int,
    on_unauthorized: Callable[[], None],
    *,
    retry_after: str | None = None,
) -> None:
    if status_code == 401:
        on_unauthorized()
        raise ManagedServiceError(
            "GATEWAY_UNAUTHORIZED", "Managed AI gateway rejected credentials"
        )
    if status_code == 403:
        raise ManagedServiceError(
            "FEATURE_DENIED", "Feature not included in license scope"
        )
    if status_code == 429:
        raise ManagedServiceError(
            "RATE_LIMITED",
            "Managed AI rate limit exceeded",
            retry_after=parse_retry_after(retry_after),
        )
    if status_code >= 500:
        raise ManagedServiceError(
            "SERVICE_ERROR", f"Managed AI service error ({status_code})"
        )


def join_gateway_path(base_url: str, path: str) -> str:
    """Join a gateway base URL and API path without duplicating a ``/v1`` prefix."""
    base = (base_url or "").strip().rstrip("/")
    normalized_path = path if path.startswith("/") else f"/{path}"
    if base.endswith("/v1") and normalized_path.startswith("/v1/"):
        base = base[:-3]
    return base + normalized_path


def _raise_for_unmapped_status(
    response: httpx.Response, *, request_url: str | None = None
) -> None:
    """Raise for any other error status without the gateway URL in the message.

    httpx names the request URL in its own message, and callers pass that text
    on to users. The error keeps its type, request and response so retries and
    diagnostics still read the status; internal gateway URL details are omitted
    from both logs and exception messages.
    """
    import httpx

    status_code = response.status_code
    if 200 <= status_code < 300:
        return
    try:
        request = response.request
    except RuntimeError:
        request = httpx.Request("POST", request_url or "https://gateway.invalid/")
    category = (
        "not_found"
        if status_code == 404
        else "client_error"
        if 400 <= status_code < 500
        else "server_error"
        if 500 <= status_code < 600
        else "unexpected_status"
    )
    logger.warning(
        "managed_gateway_http_error",
        status_code=status_code,
        category=category,
    )
    detail = (
        f"Managed AI gateway returned HTTP {status_code} (route or model not found)"
        if status_code == 404
        else f"Managed AI gateway returned HTTP {status_code}"
    )
    raise httpx.HTTPStatusError(
        detail,
        request=request,
        response=response,
    ) from None


def dispatch_managed_request(
    *,
    url: str,
    api_key: str,
    json_body: dict,
    timeout: float,
    on_unauthorized: Callable[[], None],
    deadline_monotonic: float | None = None,
) -> dict:
    """POST to the managed gateway and map failures to typed errors.

    Shared transport for both managed-AI auth models: the self-hosted
    activation-token flow (``call_managed_service``) and the cloud
    internal-key flow (``ee.licensing.managed_ai``). Only the 401 response
    is handled differently between them, so callers pass ``on_unauthorized``
    (which must raise); every other status maps identically here so the two
    paths cannot drift.
    """
    import httpx

    post_fn: Callable[..., Any]
    try:
        from tracer.services.background_transport import httpx_post

        post_fn = httpx_post
    except ImportError:
        post_fn = httpx.post

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    if deadline_monotonic is not None:
        # Resolve the remaining budget after any service-token refresh.
        timeout = min(timeout, deadline_monotonic - time.monotonic())
        if timeout <= 0:
            raise ManagedServiceError("GATEWAY_TIMEOUT", "Managed AI gateway timed out")
        headers["x-agentcc-request-timeout"] = str(max(1, int(timeout * 1000)))
    try:
        mark_paid_dispatch()
        response = post_fn(
            url,
            json=json_body,
            timeout=timeout,
            headers=headers,
        )
    except httpx.TimeoutException as exc:
        raise ManagedServiceError(
            "GATEWAY_TIMEOUT", "Managed AI gateway timed out"
        ) from exc
    except httpx.ConnectError as exc:
        raise ManagedServiceError(
            "GATEWAY_UNREACHABLE", "Cannot reach managed AI gateway"
        ) from exc

    if deadline_monotonic is not None and response.status_code in (408, 504):
        raise ManagedServiceError("GATEWAY_TIMEOUT", "Managed AI gateway timed out")
    _raise_for_managed_status(
        response.status_code,
        on_unauthorized,
        retry_after=response.headers.get("Retry-After"),
    )
    _raise_for_unmapped_status(response, request_url=url)
    data = response.json()
    if isinstance(data, dict):
        resp_headers = getattr(response, "headers", None)
        cost_header = (
            resp_headers.get("x-agentcc-cost") if resp_headers is not None else None
        )
        if cost_header is not None:
            try:
                data["_agentcc_cost"] = float(cost_header)
            except (TypeError, ValueError):
                logger.debug("invalid_agentcc_cost_header", value=str(cost_header))
    return data


async def dispatch_managed_stream(
    *,
    url: str,
    api_key: str,
    json_body: dict,
    timeout: float,
    on_unauthorized: Callable[[], None],
) -> AsyncGenerator[dict, None]:
    import httpx

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "x-agentcc-include-metadata": "true",
    }
    try:
        client_options_fn: Callable[[], dict[str, Any]]
        try:
            from tracer.services.background_transport import async_client_options

            client_options_fn = async_client_options
        except ImportError:
            client_options_fn = dict

        async with httpx.AsyncClient(timeout=timeout, **client_options_fn()) as client:
            mark_paid_dispatch()
            async with client.stream(
                "POST",
                url,
                json=json_body,
                headers=headers,
            ) as response:
                _raise_for_managed_status(
                    response.status_code,
                    on_unauthorized,
                    retry_after=response.headers.get("Retry-After"),
                )
                if response.status_code >= 400:
                    # Keep the provider's error body readable after the
                    # stream closes, so a refusal can show its reason. A
                    # failed read still raises the status error below.
                    try:
                        await response.aread()
                    except httpx.HTTPError:
                        pass
                _raise_for_unmapped_status(response, request_url=url)
                yielded_chunk = False
                async for line in response.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if not data:
                        continue
                    if data == "[DONE]":
                        return
                    chunk = json.loads(data)
                    if "error" in chunk:
                        raise ManagedServiceError(
                            "SERVICE_ERROR", "Managed AI reported a stream error"
                        )
                    yielded_chunk = True
                    yield chunk
                if yielded_chunk:
                    raise ManagedServiceError(
                        "INCOMPLETE_STREAM", "Managed AI stream ended before [DONE]"
                    )
    except (httpx.ReadError, httpx.RemoteProtocolError) as exc:
        raise ManagedServiceError(
            "INCOMPLETE_STREAM", "Managed AI stream was interrupted"
        ) from exc
    except httpx.TimeoutException as exc:
        raise ManagedServiceError(
            "GATEWAY_TIMEOUT", "Managed AI gateway timed out"
        ) from exc
    except httpx.ConnectError as exc:
        raise ManagedServiceError(
            "GATEWAY_UNREACHABLE", "Cannot reach managed AI gateway"
        ) from exc


def _require_service_token() -> ServiceToken:
    # Read the failure from this lookup, not from a retry on another thread.
    with _lock:
        token = get_service_token()
        if token is None:
            detail = _failure_state.lookup_detail or "Could not obtain service token"
            raise ManagedServiceError(
                "ACTIVATION_FAILED", detail, temporary=_failure_state.lookup_temporary
            )
    if token.scope == "oss" and not token.access_token:
        raise ManagedServiceError(
            "NO_ENTERPRISE_LICENSE", "Managed AI requires an Enterprise license"
        )
    return token


def call_managed_service(
    path: str = "/v1/chat/completions",
    *,
    json_body: dict,
    timeout: float = 30.0,
    deadline_monotonic: float | None = None,
) -> dict:
    """Make an authenticated request to the FutureAGI managed gateway.

    Self-hosted EE auth: exchange the license for a short-lived service
    token, then call the gateway with it. Raises ManagedServiceError on
    auth/service failures with typed codes.
    """
    token = _require_service_token()

    def _on_unauthorized() -> None:
        invalidate_token()
        raise ManagedServiceError(
            "TOKEN_EXPIRED", "Service token rejected — will refresh on next call"
        )

    # Activation can take seconds; re-check right before the send so a key
    # removed meanwhile stops the prompt, not just the next call.
    require_configured_license_key()
    return dispatch_managed_request(
        url=join_gateway_path(token.gateway_url, path),
        api_key=token.access_token,
        json_body=json_body,
        timeout=timeout,
        on_unauthorized=_on_unauthorized,
        deadline_monotonic=deadline_monotonic,
    )


async def stream_managed_service(
    path: str = "/v1/chat/completions",
    *,
    json_body: dict,
    timeout: float = MANAGED_STREAM_TIMEOUT_SECONDS,
) -> AsyncGenerator[dict, None]:
    token = await asyncio.to_thread(_require_service_token)

    def _on_unauthorized() -> None:
        invalidate_token()
        raise ManagedServiceError(
            "TOKEN_EXPIRED", "Service token rejected — will refresh on next call"
        )

    require_configured_license_key()  # As in call_managed_service.
    async with aclosing(
        dispatch_managed_stream(
            url=join_gateway_path(token.gateway_url, path),
            api_key=token.access_token,
            json_body=json_body,
            timeout=timeout,
            on_unauthorized=_on_unauthorized,
        )
    ) as stream:
        async for chunk in stream:
            yield chunk


class ManagedServiceError(Exception):
    def __init__(
        self,
        code: str,
        detail: str,
        *,
        retry_after: float | None = None,
        temporary: bool = False,
    ):
        self.code = code
        self.detail = detail
        self.retry_after = retry_after
        # An activation that failed in an outage: the next one may work.
        self.temporary = temporary
        super().__init__(f"{code}: {detail}")


def require_configured_license_key() -> str:
    """Return the configured license key or raise NO_ENTERPRISE_LICENSE.

    Self-hosted activation and managed-gateway paths call this before every
    request, including after activation, for callers holding a previously
    acquired token or gateway client, and (via an httpx request hook) before
    each redirect hop of a self-hosted gateway client. Activation checks
    again after its instance lookup, right before its POST. (The heartbeat
    sender has its own keyless skip, also repeated right before its POST.)
    """
    license_key = _get_configured_license_key()
    if not license_key or not license_key.strip():
        # Debug, not info: a keyless install with managed features configured
        # reaches this on every call.
        logger.debug("managed_ai_skipped_no_license_key")
        raise ManagedServiceError(
            "NO_ENTERPRISE_LICENSE", "Managed AI requires an Enterprise license"
        )
    # Do not normalize a configured key: licensed activation hashes its exact
    # bytes, and the heartbeat uses the same hash for authentication.
    return license_key


def _get_configured_license_key() -> str:
    try:
        from django.conf import settings

        configured = getattr(settings, "EE_LICENSE_KEY", "")
        if configured:
            return configured
    except Exception:
        logger.debug("activation_client_django_settings_unavailable", exc_info=True)
    return os.getenv("EE_LICENSE_KEY", "")


def _activation_config() -> tuple[str, str]:
    license_key = _get_configured_license_key()
    key_hash = hash_key(license_key) if license_key else ""
    return get_activation_url(), key_hash
