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
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

import structlog
from django.core.cache import cache
from django.utils import timezone

logger = structlog.get_logger(__name__)

_DEFAULT_SANDBOX_KEY_TTL_SECONDS = 7200
_MIN_SANDBOX_KEY_TTL_SECONDS = 60
_MAX_SANDBOX_KEY_TTL_SECONDS = 86400
_DEFAULT_SANDBOX_KEY_MAX_SPEND_USD = 25.0
_CACHE_KEY_PREFIX = "simulate:sandbox_ephemeral_key:"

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
    # Off by default: a gateway that loads its keys from the control plane
    # creates only keys that name an org_id and a user_id, a key minted
    # without an organization names neither, and a key is bound to an
    # organization only when the gateway serves it on managed models, so
    # otherwise the launch uses the shared harness key.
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


def _org_served_by_managed_route(client, organization_id: object) -> bool:
    """Whether a key bound to ``organization_id`` gets the gateway's managed route.

    Reads the org config the gateway itself routes with. A bound key's call
    goes to the org's own provider account when the org holds credentials for
    it, to the managed route only when managed models are on, and is refused
    otherwise (``providerForKey``). So the key is bound only when managed
    models are on and the org holds no credentials of its own.
    """
    import httpx

    from agentcc.services.console_models import _has_credentials
    from agentcc.services.gateway_client import GatewayClientError

    try:
        config = client.get_org_config(str(organization_id))
    except (
        GatewayClientError,
        httpx.HTTPError,
        OSError,
        ValueError,
        TypeError,
        RuntimeError,
    ) as exc:
        logger.info(
            "sandbox_ephemeral_key_org_config_unavailable",
            organization_id=str(organization_id),
            error_type=type(exc).__name__,
        )
        return False
    if not isinstance(config, dict):
        return False
    managed = config.get("managed_models")
    if not isinstance(managed, dict) or managed.get("enabled") is not True:
        return False
    providers = config.get("providers")
    for provider in (providers if isinstance(providers, dict) else {}).values():
        if (
            isinstance(provider, dict)
            and provider.get("enabled") is True
            and _has_credentials(provider)
        ):
            return False
    return True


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


def issue_ephemeral_sandbox_key(
    *,
    run_id: str,
    models: Sequence[str],
    ttl_seconds: int | None = None,
    max_spend_usd: float | None = None,
    extra_metadata: Mapping[str, str] | None = None,
    organization_id: object | None = None,
    user_id: object | None = None,
) -> EphemeralSandboxKey | None:
    """Mint a short-lived, model-scoped, spend-capped AgentCC key for one sandbox run.

    The key stops working at ``expires_at``, even if it is never revoked.
    With ``organization_id``, the key is bound to that organization and to
    ``user_id`` (the organization's id when no person is recorded for the
    run), and is billed ``platform_funded``. It is minted only when the
    gateway serves that org on the managed route
    (``_org_served_by_managed_route``); otherwise no key is minted.
    Returns ``None`` when the key cannot be created and
    ``AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY`` is not true (the default), so the
    caller keeps the deployment's ``AGENTCC_HARNESS_API_KEY``. Raises
    ``HostedHarnessError`` (503) when that setting is true and the key cannot
    be created.
    """
    from simulate.services.hosted_harness import HostedHarnessError

    if not _ephemeral_keys_enabled():
        return None

    client = _build_gateway_admin_client()
    if client is None:
        if _ephemeral_keys_required():
            raise HostedHarnessError(
                "sandbox_ephemeral_key_unavailable",
                "sandbox runs require per-run ephemeral gateway keys, but gateway admin credentials are not configured",
                status_code=503,
            )
        logger.warning(
            "sandbox_ephemeral_key_admin_token_missing",
            run_id=str(run_id),
        )
        return None

    if organization_id and not _org_served_by_managed_route(client, organization_id):
        # The launch keeps the shared harness key, which the gateway routes
        # to its own providers whatever the org's settings are.
        if _ephemeral_keys_required():
            raise HostedHarnessError(
                "sandbox_ephemeral_key_unavailable",
                "sandbox runs require per-run ephemeral gateway keys, but the gateway does not serve this organization on Future AGI managed models",
                status_code=503,
            )
        logger.info(
            "sandbox_ephemeral_key_org_not_managed",
            run_id=str(run_id),
            organization_id=str(organization_id),
        )
        return None

    scoped_models = _normalize_models(models)
    clamped_ttl = _clamp_ttl(ttl_seconds)
    spend_cap = _sandbox_key_max_spend_usd(max_spend_usd)
    expires_at = timezone.now() + timedelta(seconds=clamped_ttl)

    # budget_limit_usd + budget_period "grant" are the gateway's key budget
    # (keyscope): the key stops at spend_cap for its whole life. No "scopes"
    # entry: a scoped key could not reach /v1/messages, which the Claude
    # harness gateway (ALK_CLAUDE_GATEWAY_URL) calls with this key.
    metadata = {
        "budget_limit_usd": f"{spend_cap:.2f}",
        "budget_period": "grant",
        "scope": "simulate_sandbox",
        "run_id": str(run_id),
        "ephemeral": "true",
        "expires_at": expires_at.isoformat(),
        "ttl_seconds": str(clamped_ttl),
        "max_spend_usd": f"{spend_cap:.2f}",
    }
    if extra_metadata:
        for k, v in extra_metadata.items():
            key_str = str(k or "").strip()
            val_str = str(v or "").strip()
            if key_str and val_str:
                metadata[key_str] = val_str
    if organization_id:
        # Bound like auth_bridge.create_api_key and the playground key: the
        # gateway bills a managed call to the key's org_id (credits refuses
        # one with none: managed_org_required), and a control plane on the 733
        # snapshot creates only keys that name an org_id and a user_id. The
        # platform pays for sandbox runs, so the org's managed credit and
        # gateway budgets are not drawn; the grant budget above still applies.
        metadata["org_id"] = str(organization_id)
        metadata["user_id"] = str(user_id or organization_id)
        metadata["billing"] = "platform_funded"
    try:
        resp = client.create_key(
            name=f"sandbox-{str(run_id)[:40]}",
            owner="simulate-sandbox",
            models=scoped_models or None,
            metadata=metadata,
            expires_at=expires_at,
        )
    except Exception as exc:
        logger.warning(
            "sandbox_ephemeral_key_issue_failed",
            run_id=str(run_id),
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
            run_id=str(run_id),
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

    _remember_key_id(str(run_id), key_id, clamped_ttl)
    return EphemeralSandboxKey(
        run_id=str(run_id),
        key_id=key_id,
        api_key=raw_key,
        models=tuple(scoped_models),
        expires_at=expires_at,
        max_spend_usd=spend_cap,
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
