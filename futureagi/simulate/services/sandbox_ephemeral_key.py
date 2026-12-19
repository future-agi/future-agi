"""Per-run short-lived, model-scoped, spend-capped AgentCC keys for Simulate sandboxes.

Instead of handing a shared long-lived ``AGENTCC_HARNESS_API_KEY`` to untrusted
sandbox environments, each sandbox launch mints an ephemeral gateway key scoped
to only the models that run needs, carrying an expiration timestamp and a
per-run spend cap, and revokes it as soon as the sandbox terminates.

Readings, source scans and the scenario writer do not use these keys: their
sandboxes get a run token for the platform's model endpoint instead
(``simulate.services.reading_model_credentials``).
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import structlog
from django.core.cache import cache
from django.utils import timezone

logger = structlog.get_logger(__name__)

_DEFAULT_SANDBOX_KEY_TTL_SECONDS = 7200
_MIN_SANDBOX_KEY_TTL_SECONDS = 60
_MAX_SANDBOX_KEY_TTL_SECONDS = 86400
_DEFAULT_SANDBOX_KEY_MAX_SPEND_USD = 25.0
_DEFAULT_SANDBOX_KEY_MAX_RPM = 120
_DEFAULT_SANDBOX_KEY_MAX_TPM = 200_000
_DEFAULT_SANDBOX_KEY_MAX_CONCURRENT_REQUESTS = 16
_CACHE_KEY_PREFIX = "simulate:sandbox_ephemeral_key:"
_CHAT_REF_ALIAS_PREFIX = "chat-ref-"

try:
    from redis.exceptions import RedisError as _RedisError
except ImportError:  # pragma: no cover
    _RedisError = OSError  # type: ignore[misc,assignment]

_CACHE_ERRORS: tuple[type[Exception], ...] = (
    OSError,
    ValueError,
    TypeError,
    RuntimeError,
    _RedisError,
)

_ACTIVE_KEYS_LOCK = threading.Lock()
_ACTIVE_KEY_IDS: dict[str, str] = {}

# A revoke answered with one of these codes has taken effect: the replica that
# answered had no copy of the key and recorded its revocation for every replica
# (agentcc.services.auth_bridge counts the same answer as revoked).
_KEY_GONE_CODES = frozenset({"key_not_held_tombstoned"})
# A replica without a copy of the key only broadcasts the revoke by id and
# answers this; another try may reach a replica that holds the key.
_REVOKE_RETRY_CODES = frozenset({"revocation_not_broadcast"})
_REVOKE_RETRY_DELAYS_SECONDS = (0.5, 1.0, 2.0)


@dataclass(frozen=True)
class EphemeralSandboxKey:
    run_id: str
    key_id: str
    api_key: str
    models: tuple[str, ...]
    expires_at: datetime
    max_spend_usd: float


def _env_truthy(name: str, *, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _ephemeral_keys_enabled() -> bool:
    return _env_truthy("AGENTCC_SANDBOX_EPHEMERAL_KEYS", default=True)


def _ephemeral_keys_required() -> bool:
    # Off by default: non-calling launches switch to a per-run
    # ``reading_model_credentials`` token on ``None``, while calling launches
    # fall back to ``AGENTCC_HARNESS_API_KEY`` unless this flag is enabled to
    # fail closed with HTTP 503.
    return _env_truthy("AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY", default=False)


def _sandbox_key_max_spend_usd(override: float | None = None) -> float:
    if override is not None:
        return max(0.01, float(override))
    raw = (os.environ.get("AGENTCC_SANDBOX_KEY_MAX_SPEND_USD") or "").strip()
    if raw:
        try:
            return max(0.01, float(raw))
        except ValueError:
            pass
    return _DEFAULT_SANDBOX_KEY_MAX_SPEND_USD


def _clamp_ttl(ttl_seconds: int | None) -> int:
    raw = _DEFAULT_SANDBOX_KEY_TTL_SECONDS if ttl_seconds is None else int(ttl_seconds)
    return max(_MIN_SANDBOX_KEY_TTL_SECONDS, min(raw, _MAX_SANDBOX_KEY_TTL_SECONDS))


def _normalize_models(models: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for raw in models:
        value = str(raw or "").strip()
        if not value or value == "*" or value in seen:
            continue
        seen.add(value)
        ordered.append(value)
    return ordered


def _build_gateway_admin_client():
    admin_token = str(os.environ.get("AGENTCC_ADMIN_TOKEN") or "").strip()
    if not admin_token:
        return None
    from agentcc.services.gateway_client import (
        GatewayClient,
        resolve_gateway_internal_url,
    )

    return GatewayClient(
        base_url=resolve_gateway_internal_url(),
        admin_token=admin_token,
    )


def _remember_key_id(run_id: str, key_id: str, ttl_seconds: int) -> None:
    with _ACTIVE_KEYS_LOCK:
        _ACTIVE_KEY_IDS[run_id] = key_id
    try:
        cache.set(
            f"{_CACHE_KEY_PREFIX}{run_id}",
            key_id,
            timeout=ttl_seconds + 3600,
        )
    except _CACHE_ERRORS:
        logger.debug("sandbox_ephemeral_key_cache_store_failed", run_id=run_id)


def _pop_key_id(run_id: str, *, expected_key_id: str | None = None) -> str | None:
    cache_key = f"{_CACHE_KEY_PREFIX}{run_id}"
    with _ACTIVE_KEYS_LOCK:
        if expected_key_id is not None:
            current = _ACTIVE_KEY_IDS.get(run_id)
            if current == expected_key_id:
                _ACTIVE_KEY_IDS.pop(run_id, None)
                key_id: str | None = expected_key_id
            else:
                key_id = None
        else:
            key_id = _ACTIVE_KEY_IDS.pop(run_id, None)
    if expected_key_id is not None:
        try:
            cached = cache.get(cache_key)
            if isinstance(cached, str) and cached.strip() == expected_key_id:
                cache.delete(cache_key)
        except _CACHE_ERRORS:
            logger.debug("sandbox_ephemeral_key_cache_delete_failed", run_id=run_id)
        return key_id
    if key_id is None:
        try:
            cached = cache.get(cache_key)
            if isinstance(cached, str) and cached.strip():
                key_id = cached.strip()
        except _CACHE_ERRORS:
            logger.debug("sandbox_ephemeral_key_cache_read_failed", run_id=run_id)
            key_id = None
    try:
        cache.delete(cache_key)
    except _CACHE_ERRORS:
        logger.debug("sandbox_ephemeral_key_cache_delete_failed", run_id=run_id)
    return key_id


def _peek_key_id(run_id: str) -> str | None:
    with _ACTIVE_KEYS_LOCK:
        key_id = _ACTIVE_KEY_IDS.get(run_id)
    if key_id is not None:
        return key_id
    try:
        cached = cache.get(f"{_CACHE_KEY_PREFIX}{run_id}")
    except _CACHE_ERRORS:
        logger.debug("sandbox_ephemeral_key_cache_read_failed", run_id=run_id)
        return None
    if isinstance(cached, str) and cached.strip():
        return cached.strip()
    return None


def _forget_key_id_in_memory(run_id: str, key_id: str) -> None:
    """Drop ``key_id`` from process memory only while it is still the key
    recorded for ``run_id``. The cache entry stays (it expires with the key),
    so a later call can try the revoke again."""
    with _ACTIVE_KEYS_LOCK:
        if _ACTIVE_KEY_IDS.get(run_id) == key_id:
            del _ACTIVE_KEY_IDS[run_id]


def _chat_ref_cache_key(provider_ref: str) -> str:
    return f"{_CACHE_KEY_PREFIX}{_CHAT_REF_ALIAS_PREFIX}{provider_ref}"


def remember_ephemeral_sandbox_key_alias(
    provider_ref: str,
    key_id: str,
    ttl_seconds: int | None = None,
) -> None:
    """Record which ephemeral key belongs to a chat sandbox ref in cache only."""
    ref = str(provider_ref or "").strip()
    resolved_key_id = str(key_id or "").strip()
    if not ref or not resolved_key_id:
        return
    clamped_ttl = _clamp_ttl(ttl_seconds)
    try:
        cache.set(
            _chat_ref_cache_key(ref),
            resolved_key_id,
            timeout=clamped_ttl + 3600,
        )
    except _CACHE_ERRORS:
        logger.debug(
            "sandbox_ephemeral_key_alias_cache_store_failed",
            provider_ref=ref,
        )


def _peek_chat_ref_key_id(provider_ref: str) -> str | None:
    ref = str(provider_ref or "").strip()
    if not ref:
        return None
    try:
        cached = cache.get(_chat_ref_cache_key(ref))
    except _CACHE_ERRORS:
        logger.debug(
            "sandbox_ephemeral_key_alias_cache_read_failed",
            provider_ref=ref,
        )
        return None
    if isinstance(cached, str) and cached.strip():
        return cached.strip()
    return None


def _clear_chat_ref_key_id(provider_ref: str, *, expected_key_id: str) -> None:
    ref = str(provider_ref or "").strip()
    if not ref:
        return
    cache_key = _chat_ref_cache_key(ref)
    try:
        cached = cache.get(cache_key)
        if isinstance(cached, str) and cached.strip() == expected_key_id:
            cache.delete(cache_key)
    except _CACHE_ERRORS:
        logger.debug(
            "sandbox_ephemeral_key_alias_cache_delete_failed",
            provider_ref=ref,
        )


def _acquire_gateway_admin_client(run_id_str: str) -> Any:
    from simulate.services.hosted_harness import HostedHarnessError

    client = _build_gateway_admin_client()
    if client is not None:
        return client
    if _ephemeral_keys_required():
        raise HostedHarnessError(
            "sandbox_ephemeral_key_unavailable",
            "sandbox runs require per-run ephemeral gateway keys, but gateway admin credentials are not configured",
            status_code=503,
        )
    logger.warning(
        "sandbox_ephemeral_key_admin_token_missing",
        run_id=run_id_str,
    )
    return None


def _resolve_platform_org_id() -> str:
    from simulate.services.rl_gateway_metering import platform_org

    try:
        org = platform_org()
    except Exception as exc:  # noqa: BLE001 - non-DB tests or transient DB lookup failures fall back safely
        logger.warning(
            "sandbox_ephemeral_key_platform_org_unavailable",
            error_type=type(exc).__name__,
        )
        return ""
    return str(getattr(org, "id", "") or "").strip()


def _positive_int_setting(name: str, default: int, override: int | None = None) -> int:
    if override is not None:
        return max(1, int(override))
    from django.conf import settings
    from django.core.exceptions import ImproperlyConfigured

    try:
        raw = getattr(settings, name, default)
        return max(1, int(raw if raw is not None else default))
    except (ImproperlyConfigured, TypeError, ValueError):
        return default


def _issue_with_client(
    *,
    client: Any,
    run_id_str: str,
    models: Sequence[str],
    organization_id: Any,
    workspace_id: Any = None,
    user_id: Any = None,
    ttl_seconds: int | None = None,
    max_spend_usd: float | None = None,
    extra_metadata: Mapping[str, str] | None = None,
    speech_relay: bool = False,
    platform_funded: bool = False,
    max_rpm: int | None = None,
    max_tpm: int | None = None,
    max_concurrent_requests: int | None = None,
    fairness_organization_id: Any = None,
) -> EphemeralSandboxKey | None:
    from simulate.services.hosted_harness import HostedHarnessError

    resolved_org_id = str(organization_id or "").strip()
    if not resolved_org_id:
        if _ephemeral_keys_required():
            raise HostedHarnessError(
                "sandbox_ephemeral_key_org_required",
                "sandbox runs require an organization to issue a per-run ephemeral gateway key",
                status_code=503,
            )
        logger.warning(
            "sandbox_ephemeral_key_org_missing",
            run_id=run_id_str,
        )
        return None

    resolved_workspace_id = str(workspace_id or "").strip()
    resolved_user_id = str(user_id or "").strip() or f"sandbox:{run_id_str[:200]}"

    scoped_models = _normalize_models(models)
    clamped_ttl = _clamp_ttl(ttl_seconds)
    spend_cap = _sandbox_key_max_spend_usd(max_spend_usd)
    expires_at = timezone.now() + timedelta(seconds=clamped_ttl)

    from agentcc.services.key_metadata import (
        KEY_BILLING_METADATA,
        PLATFORM_FUNDED_BILLING,
        PLATFORM_SPEECH_RELAY,
        reserved_key_metadata_names,
    )

    metadata: dict[str, str] = {}
    if extra_metadata:
        normalized_extra = {
            str(raw_key or "").strip(): str(raw_value or "").strip()
            for raw_key, raw_value in extra_metadata.items()
        }
        reserved = set(reserved_key_metadata_names(normalized_extra))
        for key_str, val_str in normalized_extra.items():
            if key_str and val_str and key_str not in reserved:
                metadata[key_str] = val_str

    # budget_limit_usd + budget_period "grant" are the gateway's key budget
    # (keyscope): the key stops at spend_cap for its whole life. No "scopes"
    # entry: a scoped key could not reach /v1/messages, which the Claude
    # harness gateway (ALK_CLAUDE_GATEWAY_URL) calls with this key.
    resolved_rpm = _positive_int_setting(
        "AGENTCC_SANDBOX_KEY_MAX_RPM", _DEFAULT_SANDBOX_KEY_MAX_RPM, max_rpm
    )
    resolved_tpm = _positive_int_setting(
        "AGENTCC_SANDBOX_KEY_MAX_TPM", _DEFAULT_SANDBOX_KEY_MAX_TPM, max_tpm
    )
    resolved_concurrent = _positive_int_setting(
        "AGENTCC_SANDBOX_KEY_MAX_CONCURRENT_REQUESTS",
        _DEFAULT_SANDBOX_KEY_MAX_CONCURRENT_REQUESTS,
        max_concurrent_requests,
    )
    resolved_fairness_org_id = (
        str(fairness_organization_id or "").strip() or resolved_org_id
    )
    metadata.update(
        {
            "budget_limit_usd": f"{spend_cap:.2f}",
            "budget_period": "grant",
            "scope": "simulate_sandbox",
            "run_id": run_id_str,
            "ephemeral": "true",
            "expires_at": expires_at.isoformat(),
            "ttl_seconds": str(clamped_ttl),
            "max_spend_usd": f"{spend_cap:.2f}",
            "max_rpm": str(resolved_rpm),
            "max_tpm": str(resolved_tpm),
            "max_concurrent_requests": str(resolved_concurrent),
            "org_id": resolved_org_id,
            "organization_id": resolved_fairness_org_id,
            "user_id": resolved_user_id,
        }
    )
    if resolved_workspace_id:
        metadata["workspace_id"] = resolved_workspace_id
    if speech_relay:
        metadata[PLATFORM_SPEECH_RELAY] = "true"
    if platform_funded:
        metadata[KEY_BILLING_METADATA] = PLATFORM_FUNDED_BILLING
    try:
        resp = client.create_key(
            name=f"sandbox-{run_id_str[:40]}",
            owner="simulate-sandbox",
            models=scoped_models or None,
            metadata=metadata,
            expires_at=expires_at,
        )
    except Exception as exc:
        logger.warning(
            "sandbox_ephemeral_key_issue_failed",
            run_id=run_id_str,
            error_type=type(exc).__name__,
        )
        if _ephemeral_keys_required():
            raise HostedHarnessError(
                "sandbox_ephemeral_key_issue_failed",
                "failed to issue short-lived gateway key for sandbox run",
                status_code=503,
                retryable=True,
            ) from exc
        return None

    key_id = str(resp.get("id") or "").strip()
    raw_key = str(resp.get("key") or "").strip()
    if not key_id or not raw_key:
        logger.warning(
            "sandbox_ephemeral_key_incomplete_response",
            run_id=run_id_str,
            has_id=bool(key_id),
            has_key=bool(raw_key),
        )
        if _ephemeral_keys_required():
            raise HostedHarnessError(
                "sandbox_ephemeral_key_issue_failed",
                "gateway returned an incomplete ephemeral sandbox key response",
                status_code=503,
                retryable=True,
            )
        return None

    _remember_key_id(run_id_str, key_id, clamped_ttl)
    return EphemeralSandboxKey(
        run_id=run_id_str,
        key_id=key_id,
        api_key=raw_key,
        models=tuple(scoped_models),
        expires_at=expires_at,
        max_spend_usd=spend_cap,
    )


def issue_ephemeral_sandbox_key(
    *,
    run_id: str,
    models: Sequence[str],
    organization_id: Any,
    workspace_id: Any = None,
    user_id: Any = None,
    ttl_seconds: int | None = None,
    max_spend_usd: float | None = None,
    extra_metadata: Mapping[str, str] | None = None,
    speech_relay: bool = False,
    platform_funded: bool = False,
    max_rpm: int | None = None,
    max_tpm: int | None = None,
    max_concurrent_requests: int | None = None,
) -> EphemeralSandboxKey | None:
    """Mint a short-lived, model-scoped, spend-capped AgentCC key for one sandbox run.

    Every minted key is bound to ``organization_id`` (and ``workspace_id`` when
    present) so the gateway resolves only that organization's providers. When
    ``user_id`` is omitted, a non-UUID per-run identifier is stamped to satisfy
    control-plane key ownership checks without claiming a person UUID identity.
    ``speech_relay`` and ``platform_funded`` are explicit server-side flags; any
    reserved keys in ``extra_metadata`` are stripped.
    Returns ``None`` when the key cannot be created and
    ``AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY`` is not true (the default);
    non-calling sandbox launches switch to a per-run ``reading_model_credentials``
    token on ``None`` while calling launches keep the deployment's
    ``AGENTCC_HARNESS_API_KEY``. Raises ``HostedHarnessError`` (503) directly
    when that setting is true and the key cannot be created.
    """
    if not _ephemeral_keys_enabled():
        return None

    run_id_str = str(run_id)
    client = _acquire_gateway_admin_client(run_id_str)
    if client is None:
        return None
    return _issue_with_client(
        client=client,
        run_id_str=run_id_str,
        models=models,
        organization_id=organization_id,
        workspace_id=workspace_id,
        user_id=user_id,
        ttl_seconds=ttl_seconds,
        max_spend_usd=max_spend_usd,
        extra_metadata=extra_metadata,
        speech_relay=speech_relay,
        platform_funded=platform_funded,
        max_rpm=max_rpm,
        max_tpm=max_tpm,
        max_concurrent_requests=max_concurrent_requests,
    )


def issue_platform_sandbox_key(
    *,
    run_id: str,
    models: Sequence[str],
    customer_organization_id: Any = None,
    customer_workspace_id: Any = None,
    ttl_seconds: int | None = None,
    max_spend_usd: float | None = None,
    max_rpm: int | None = None,
    max_tpm: int | None = None,
    max_concurrent_requests: int | None = None,
) -> EphemeralSandboxKey | None:
    """Mint a per-run sandbox key owned by the platform's own organization.

    The simulator's model providers live on the platform org, never the customer
    org. Customer org and workspace ids are kept only as non-identity metadata
    for attribution; the key carries the platform speech relay marker and
    ``billing=platform_funded`` so gateway budgets, managed credits, and gateway
    request billing are not charged.
    """
    if not _ephemeral_keys_enabled():
        return None

    run_id_str = str(run_id)
    client = _acquire_gateway_admin_client(run_id_str)
    if client is None:
        return None
    attribution: dict[str, str] = {}
    customer_org = str(customer_organization_id or "").strip()
    if customer_org:
        attribution["customer_org_id"] = customer_org
    customer_workspace = str(customer_workspace_id or "").strip()
    if customer_workspace:
        attribution["customer_workspace_id"] = customer_workspace
    return _issue_with_client(
        client=client,
        run_id_str=run_id_str,
        models=models,
        organization_id=_resolve_platform_org_id() or None,
        ttl_seconds=ttl_seconds,
        max_spend_usd=max_spend_usd,
        extra_metadata=attribution or None,
        speech_relay=True,
        platform_funded=True,
        max_rpm=max_rpm,
        max_tpm=max_tpm,
        max_concurrent_requests=max_concurrent_requests,
        fairness_organization_id=customer_org or None,
    )


def revoke_ephemeral_sandbox_key(run_id: str, *, key_id: str | None = None) -> bool:
    """Revoke the ephemeral gateway key issued for ``run_id`` (best-effort, idempotent).

    The cached key id is kept until the gateway confirms the key is gone
    (revoked, 404, or recorded for every replica by one without a copy),
    so a later call for the same run can try again until the entry expires.
    """
    run_id = str(run_id)
    explicit_id = (key_id or "").strip()
    resolved_id = explicit_id or _peek_key_id(run_id)
    if not resolved_id:
        return False

    client = _build_gateway_admin_client()
    if client is None:
        _forget_key_id_in_memory(run_id, resolved_id)
        return False
    import httpx

    from agentcc.services.gateway_client import GatewayClientError

    delays = iter(_REVOKE_RETRY_DELAYS_SECONDS)
    while True:
        try:
            client.revoke_key(resolved_id)
            break
        except (
            GatewayClientError,
            httpx.HTTPError,
            OSError,
            ValueError,
            TypeError,
            RuntimeError,
        ) as exc:
            error_code = getattr(exc, "error_code", None)
            if (
                getattr(exc, "status_code", None) == 404
                or error_code in _KEY_GONE_CODES
            ):
                break
            delay = next(delays, None) if error_code in _REVOKE_RETRY_CODES else None
            if delay is None:
                logger.warning(
                    "sandbox_ephemeral_key_revoke_failed",
                    run_id=run_id,
                    key_id=resolved_id,
                    error_type=type(exc).__name__,
                    error_code=error_code,
                )
                _forget_key_id_in_memory(run_id, resolved_id)
                return False
            time.sleep(delay)
    # Only clear tracked state matching resolved_id so a late abort cannot erase a newer attempt's key.
    _pop_key_id(run_id, expected_key_id=resolved_id)
    return True


def revoke_ephemeral_sandbox_key_by_ref(
    conversation_id: Any,
    provider_ref: str,
    *,
    key_id: str | None = None,
    has_other_live_lease: Callable[[], bool],
) -> bool:
    """Revoke the ephemeral key for a specific chat sandbox without revoking a successor's key."""
    chat_run_id = f"chat-{conversation_id}"
    explicit_id = (key_id or "").strip()
    if explicit_id:
        revoked = revoke_ephemeral_sandbox_key(chat_run_id, key_id=explicit_id)
        if revoked:
            _clear_chat_ref_key_id(provider_ref, expected_key_id=explicit_id)
        return revoked

    ref_key_id = _peek_chat_ref_key_id(provider_ref)
    if ref_key_id:
        revoked = revoke_ephemeral_sandbox_key(chat_run_id, key_id=ref_key_id)
        if revoked:
            _clear_chat_ref_key_id(provider_ref, expected_key_id=ref_key_id)
        return revoked

    # Capture fallback_id before checking live leases so a concurrent start mints a distinct key.
    fallback_id = _peek_key_id(chat_run_id)
    if not fallback_id or has_other_live_lease():
        return False
    return revoke_ephemeral_sandbox_key(chat_run_id, key_id=fallback_id)
