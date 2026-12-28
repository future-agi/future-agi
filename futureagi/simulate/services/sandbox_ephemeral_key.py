"""Per-run short-lived, model-scoped, spend-capped AgentCC keys for Simulate sandboxes.

Instead of handing a shared long-lived ``AGENTCC_HARNESS_API_KEY`` to untrusted
sandbox environments, each sandbox launch mints an ephemeral gateway key scoped
to only the models that run needs, carrying an expiration timestamp and a
per-run spend cap, and revokes it as soon as the sandbox terminates.

A reading's launch makes a temporary gateway key and passes it in the secrets
file, alongside a run token for the platform's model endpoint
(``simulate.services.reading_model_credentials``). The scenario writer keeps
its own launch and run token.
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured
from django.utils import timezone

from tfc.ee_loader import is_cloud_env

logger = structlog.get_logger(__name__)

_DEFAULT_SANDBOX_KEY_TTL_SECONDS = 7200
_MIN_SANDBOX_KEY_TTL_SECONDS = 60
_MAX_SANDBOX_KEY_TTL_SECONDS = 86400
_DEFAULT_SANDBOX_KEY_MAX_SPEND_USD = 25.0
_DEFAULT_SANDBOX_KEY_MAX_RPM = 120
_DEFAULT_SANDBOX_KEY_MAX_TPM = 200_000
_DEFAULT_SANDBOX_KEY_MAX_CONCURRENT_REQUESTS = 16
_CACHE_KEY_PREFIX = "simulate:sandbox_ephemeral_key:"
_KEY_REGISTRY_CACHE_KEY = "simulate:sandbox_ephemeral_key_registry:v1"
_KEY_REGISTRY_TTL_SECONDS = _MAX_SANDBOX_KEY_TTL_SECONDS + 86400
_DEFAULT_SWEEP_MAX_KEYS = 200
_DEFAULT_SWEEP_MAX_DURATION_SECONDS = 90.0
_SWEEP_DROP_GRACE_SECONDS = 86400
_SWEEP_MAX_FAILED_ATTEMPTS = 20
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
    organization_id: str = ""


def _env_truthy(name: str, *, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _ephemeral_keys_enabled() -> bool:
    return _env_truthy("AGENTCC_SANDBOX_EPHEMERAL_KEYS", default=True)


def _cloud_deployment() -> str:
    try:
        from django.conf import settings

        return str(getattr(settings, "CLOUD_DEPLOYMENT", "") or "")
    except ImproperlyConfigured:
        return os.environ.get("CLOUD_DEPLOYMENT", "")


def _ephemeral_keys_required() -> bool:
    """Whether a sandbox launch must refuse (HTTP 503) rather than fall back to
    the shared ``AGENTCC_HARNESS_API_KEY`` when its per-run key cannot be minted.

    ``AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY`` decides when it is set to a
    non-blank value, in either direction (``false`` is the Cloud rollback).
    Unset or blank, it is on when ``CLOUD_DEPLOYMENT`` names a Future AGI Cloud
    region and off on a self-hosted install, where no platform organization may
    resolve and every calling launch would be refused.
    """
    raw = (os.environ.get("AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY") or "").strip()
    if raw:
        return raw.lower() in {"1", "true", "yes", "on"}
    return is_cloud_env(_cloud_deployment())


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


_SUPPORTED_SPEECH_RELAY_PROVIDERS = frozenset({"deepgram", "cartesia"})
_SPEECH_RELAY_MODEL_PREFIXES = tuple(
    f"{provider}/" for provider in sorted(_SUPPORTED_SPEECH_RELAY_PROVIDERS)
)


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


def _normalize_deepgram_tts_model(model: str) -> str:
    """Match ``agentcc-gateway/internal/providers/speech/speech.go:splitAura``.

    Deepgram encodes the speaker voice inside the model parameter (for example
    ``aura-2-andromeda-en`` -> ``aura-2``, ``aura-asteria-en`` -> ``aura``), and
    AgentCC authorizes the request against the normalized family name.
    """
    for family in ("aura-2", "aura"):
        if model == family or model.startswith(f"{family}-"):
            return family
    return model


def _speech_model_id(
    provider: str, raw_model: str, *, normalize_aura: bool = False
) -> str:
    model = raw_model.strip()
    prefix = f"{provider}/"
    if model.lower().startswith(prefix):
        model = model[len(prefix) :].strip()
    if normalize_aura and provider == "deepgram":
        model = _normalize_deepgram_tts_model(model)
    return f"{provider}/{model}" if model else ""


def _has_speech_relay_model(models: Sequence[str]) -> bool:
    return any(
        model.lower().startswith(_SPEECH_RELAY_MODEL_PREFIXES) for model in models
    )


def simulator_speech_relay_models(
    simulator_env: Mapping[str, str] | None = None,
) -> list[str]:
    """Return AgentCC model allowlist entries required by hosted simulator speech.

    Hosted voice runs relay Deepgram and Cartesia STT/TTS WebSockets through
    AgentCC using the same per-run ephemeral key that carries the LLM model
    allowlist. AgentCC enforces ``apiKey.CanAccessModel`` on both Deepgram
    (``/deepgram/v1/{listen,speak}``, with Aura voices normalized via
    ``splitAura``) and Cartesia (``/cartesia/tts/websocket`` per message and
    ``/cartesia/stt/websocket``).

    Returns both the exact configured/default gateway model IDs (compatible
    with pre-wildcard gateways) and vendor-scoped wildcards (``deepgram/*``,
    ``cartesia/*`` — speech-only providers in AgentCC) so future ALK speech
    model defaults do not break hosted voice runs.
    """
    env = simulator_env or {}

    def _resolve_slot(
        provider_key: str, model_key: str, *, default_provider: str = ""
    ) -> tuple[str, str]:
        env_provider = str(env.get(provider_key) or "").strip().lower()
        env_model = str(env.get(model_key) or "").strip()
        os_provider = str(os.environ.get(provider_key) or "").strip().lower()
        os_model = str(os.environ.get(model_key) or "").strip()
        if env_provider:
            if env_model:
                return env_provider, env_model
            if os_model and (not os_provider or os_provider == env_provider):
                return env_provider, os_model
            return env_provider, ""
        provider = os_provider or default_provider
        return provider, env_model or os_model

    stt_provider, stt_model = _resolve_slot(
        "SIMULATOR_STT_PROVIDER",
        "SIMULATOR_STT_MODEL",
        default_provider="deepgram",
    )
    tts_provider, tts_model = _resolve_slot(
        "SIMULATOR_TTS_PROVIDER",
        "SIMULATOR_TTS_MODEL",
    )

    models: list[str] = []
    providers: list[str] = []

    if stt_provider in _SUPPORTED_SPEECH_RELAY_PROVIDERS:
        providers.append(stt_provider)
        default_stt = "nova-3" if stt_provider == "deepgram" else "ink-2"
        entry = _speech_model_id(stt_provider, stt_model or default_stt)
        if entry:
            models.append(entry)

    # When SIMULATOR_TTS_PROVIDER is unset, ALK's simulator_voice defaults to
    # Cartesia (sonic-3.6 / sonic-3) whenever AGENTCC_API_KEY is present, while
    # fallback paths can use Deepgram Aura (aura-asteria-en -> deepgram/aura,
    # aura-2-andromeda-en -> deepgram/aura-2).
    if tts_provider in _SUPPORTED_SPEECH_RELAY_PROVIDERS:
        providers.append(tts_provider)
        if tts_provider == "cartesia":
            if tts_model:
                entry = _speech_model_id("cartesia", tts_model)
                if entry:
                    models.append(entry)
            else:
                models.extend(("cartesia/sonic-3.6", "cartesia/sonic-3"))
        else:
            if tts_model:
                entry = _speech_model_id("deepgram", tts_model, normalize_aura=True)
                if entry:
                    models.append(entry)
            else:
                models.extend(("deepgram/aura-2", "deepgram/aura"))
    elif not tts_provider:
        providers.extend(("cartesia", "deepgram"))
        models.extend(
            (
                "cartesia/sonic-3.6",
                "cartesia/sonic-3",
                "deepgram/aura-2",
                "deepgram/aura",
            )
        )

    for provider in providers:
        models.append(f"{provider}/*")

    return _normalize_models(models)


def _build_gateway_admin_client():
    admin_token = str(os.environ.get("AGENTCC_ADMIN_TOKEN") or "").strip()
    if not admin_token:
        return None
    from agentcc.services.gateway_client import (
        GatewayClient,
        resolve_gateway_admin_url,
        resolve_gateway_internal_url,
    )

    return GatewayClient(
        base_url=resolve_gateway_internal_url(),
        admin_token=admin_token,
        admin_base_url=resolve_gateway_admin_url(),
    )


def _normalize_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _parse_expires_at(raw: Any) -> datetime | None:
    if isinstance(raw, datetime):
        return _normalize_utc(raw)
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return _normalize_utc(datetime.fromisoformat(raw))
    except ValueError:
        return None


def _resolve_registry_redis_client() -> Any | None:
    try:
        from django_redis import get_redis_connection
    except ImportError:
        return None
    try:
        return get_redis_connection("default")
    except Exception:  # noqa: BLE001 - safe fallback when default cache is not Redis
        return None


def _decode_redis_text(raw: Any) -> str | None:
    if isinstance(raw, bytes):
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            return None
    if isinstance(raw, str):
        return raw
    return None


def _decode_registry_entry(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, dict):
        return dict(raw)
    text = _decode_redis_text(raw)
    if not text:
        return None
    try:
        parsed = json.loads(text)
    except ValueError:
        return None
    return dict(parsed) if isinstance(parsed, dict) else None


def _load_key_registry_from_cache() -> dict[str, dict[str, Any]]:
    try:
        raw = cache.get(_KEY_REGISTRY_CACHE_KEY)
    except _CACHE_ERRORS:
        logger.debug("sandbox_ephemeral_key_registry_read_failed")
        return {}
    if not isinstance(raw, dict):
        return {}
    return {
        str(k): dict(v)
        for k, v in raw.items()
        if isinstance(k, str) and k.strip() and isinstance(v, dict)
    }


def _save_key_registry_to_cache(registry: dict[str, dict[str, Any]]) -> None:
    try:
        if not registry:
            cache.delete(_KEY_REGISTRY_CACHE_KEY)
        else:
            cache.set(
                _KEY_REGISTRY_CACHE_KEY,
                registry,
                timeout=_KEY_REGISTRY_TTL_SECONDS,
            )
    except _CACHE_ERRORS:
        logger.debug("sandbox_ephemeral_key_registry_write_failed")


def _update_registry_entry(
    key_id: str,
    updater: Callable[[dict[str, Any] | None], dict[str, Any] | None],
) -> dict[str, Any] | None:
    client = _resolve_registry_redis_client()
    if client is not None:
        try:
            existing = _decode_registry_entry(
                client.hget(_KEY_REGISTRY_CACHE_KEY, key_id)
            )
            updated = updater(existing)
            if updated is None:
                client.hdel(_KEY_REGISTRY_CACHE_KEY, key_id)
                return None
            client.hset(_KEY_REGISTRY_CACHE_KEY, key_id, json.dumps(updated))
            client.expire(_KEY_REGISTRY_CACHE_KEY, _KEY_REGISTRY_TTL_SECONDS)
            return updated
        except _CACHE_ERRORS:
            logger.debug("sandbox_ephemeral_key_registry_write_failed")
            return None

    with _ACTIVE_KEYS_LOCK:
        registry = _load_key_registry_from_cache()
        existing = registry.get(key_id)
        updated = updater(dict(existing) if existing is not None else None)
        if updated is None:
            if key_id in registry:
                del registry[key_id]
                _save_key_registry_to_cache(registry)
            return None
        registry[key_id] = updated
        _save_key_registry_to_cache(registry)
        return updated


def _record_key_in_registry(
    run_id: str,
    key_id: str,
    expires_at: datetime,
    *,
    revoke_requested: bool = False,
) -> None:
    expires_iso = _normalize_utc(expires_at).isoformat()

    def _apply(existing: dict[str, Any] | None) -> dict[str, Any]:
        prev = existing or {}
        return {
            "run_id": run_id,
            "expires_at": expires_iso,
            "revoke_requested": bool(revoke_requested or prev.get("revoke_requested")),
            "attempts": int(prev.get("attempts") or 0),
            "last_attempt_at": prev.get("last_attempt_at"),
        }

    _update_registry_entry(key_id, _apply)


def _mark_key_revoke_pending(
    run_id: str, key_id: str, *, now: datetime | None = None
) -> None:
    fallback_iso = _normalize_utc(now or timezone.now()).isoformat()

    def _apply(existing: dict[str, Any] | None) -> dict[str, Any]:
        if existing is not None:
            existing["run_id"] = existing.get("run_id") or run_id
            existing["revoke_requested"] = True
            existing.setdefault("attempts", 0)
            existing.setdefault("last_attempt_at", None)
            return existing
        return {
            "run_id": run_id,
            "expires_at": fallback_iso,
            "revoke_requested": True,
            "attempts": 0,
            "last_attempt_at": None,
        }

    _update_registry_entry(key_id, _apply)


def _record_key_sweep_failure(
    run_id: str, key_id: str, *, now: datetime
) -> dict[str, Any] | None:
    now_iso = _normalize_utc(now).isoformat()

    def _apply(existing: dict[str, Any] | None) -> dict[str, Any]:
        entry = dict(existing) if existing is not None else {}
        entry["run_id"] = entry.get("run_id") or run_id
        entry.setdefault("expires_at", now_iso)
        entry["revoke_requested"] = True
        entry["attempts"] = int(entry.get("attempts") or 0) + 1
        entry["last_attempt_at"] = now_iso
        return entry

    return _update_registry_entry(key_id, _apply)


def _remove_key_from_registry(key_id: str) -> None:
    client = _resolve_registry_redis_client()
    if client is not None:
        try:
            client.hdel(_KEY_REGISTRY_CACHE_KEY, key_id)
        except _CACHE_ERRORS:
            logger.debug("sandbox_ephemeral_key_registry_write_failed")
        return

    with _ACTIVE_KEYS_LOCK:
        registry = _load_key_registry_from_cache()
        if key_id in registry:
            del registry[key_id]
            _save_key_registry_to_cache(registry)


def _clear_key_registry() -> None:
    client = _resolve_registry_redis_client()
    if client is not None:
        try:
            client.delete(_KEY_REGISTRY_CACHE_KEY)
        except _CACHE_ERRORS:
            logger.debug("sandbox_ephemeral_key_registry_write_failed")
    try:
        cache.delete(_KEY_REGISTRY_CACHE_KEY)
    except _CACHE_ERRORS:
        logger.debug("sandbox_ephemeral_key_registry_write_failed")


def list_tracked_sandbox_keys() -> dict[str, dict[str, Any]]:
    """Return a copy of all minted sandbox gateway keys tracked for expiry/revoke."""
    client = _resolve_registry_redis_client()
    if client is not None:
        try:
            raw_map = client.hgetall(_KEY_REGISTRY_CACHE_KEY)
        except _CACHE_ERRORS:
            logger.debug("sandbox_ephemeral_key_registry_read_failed")
            return {}
        if not isinstance(raw_map, dict):
            return {}
        result: dict[str, dict[str, Any]] = {}
        for raw_key, raw_val in raw_map.items():
            key_text = _decode_redis_text(raw_key)
            if not key_text or not key_text.strip():
                continue
            entry = _decode_registry_entry(raw_val)
            if entry is not None:
                result[key_text] = entry
        return result

    with _ACTIVE_KEYS_LOCK:
        return _load_key_registry_from_cache()


def _remember_key_id(
    run_id: str,
    key_id: str,
    ttl_seconds: int,
    *,
    expires_at: datetime | None = None,
) -> None:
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
    resolved_expiry = expires_at or (timezone.now() + timedelta(seconds=ttl_seconds))
    _record_key_in_registry(run_id, key_id, resolved_expiry)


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
    if speech_relay and scoped_models and not _has_speech_relay_model(scoped_models):
        scoped_models = _normalize_models(
            [*scoped_models, *simulator_speech_relay_models()]
        )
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

    _remember_key_id(run_id_str, key_id, clamped_ttl, expires_at=expires_at)
    return EphemeralSandboxKey(
        run_id=run_id_str,
        key_id=key_id,
        api_key=raw_key,
        models=tuple(scoped_models),
        expires_at=expires_at,
        max_spend_usd=spend_cap,
        organization_id=resolved_org_id,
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
    Returns ``None`` when the key cannot be created and per-run keys are not
    required (``_ephemeral_keys_required``: off by default on a self-hosted
    install, on by default on Future AGI Cloud);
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
    extra_metadata: Mapping[str, str] | None = None,
    speech_relay: bool = True,
    max_rpm: int | None = None,
    max_tpm: int | None = None,
    max_concurrent_requests: int | None = None,
) -> EphemeralSandboxKey | None:
    """Mint a per-run sandbox key owned by the platform's own organization.

    The simulator's model providers live on the platform org, never the customer
    org. Customer org and workspace ids are kept only as non-identity metadata
    for attribution; the key carries the platform speech relay marker unless
    ``speech_relay=False`` and ``billing=platform_funded`` so gateway budgets,
    managed credits, and gateway request billing are not charged.
    """
    if not _ephemeral_keys_enabled():
        return None

    run_id_str = str(run_id)
    client = _acquire_gateway_admin_client(run_id_str)
    if client is None:
        return None
    attribution: dict[str, str] = dict(extra_metadata) if extra_metadata else {}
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
        speech_relay=speech_relay,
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
        _mark_key_revoke_pending(run_id, resolved_id)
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
                _mark_key_revoke_pending(run_id, resolved_id)
                _forget_key_id_in_memory(run_id, resolved_id)
                return False
            time.sleep(delay)
    # Only clear tracked state matching resolved_id so a late abort cannot erase a newer attempt's key.
    _pop_key_id(run_id, expected_key_id=resolved_id)
    _remove_key_from_registry(resolved_id)
    return True


def _sweep_sort_key(
    item: tuple[str, dict[str, Any], datetime | None],
) -> tuple[bool, str, str, str]:
    key_id, entry, expires_at = item
    last_attempt = entry.get("last_attempt_at")
    last_attempt_str = last_attempt if isinstance(last_attempt, str) else ""
    expires_str = expires_at.isoformat() if expires_at is not None else ""
    return (bool(last_attempt_str), last_attempt_str, expires_str, key_id)


def sweep_sandbox_ephemeral_keys(
    *,
    now: datetime | None = None,
    max_keys: int = _DEFAULT_SWEEP_MAX_KEYS,
    max_duration_seconds: float = _DEFAULT_SWEEP_MAX_DURATION_SECONDS,
    monotonic: Callable[[], float] | None = None,
) -> dict[str, int]:
    """Retire recorded sandbox gateway keys past their expiry and retry any
    unconfirmed revokes until the gateway confirms them (2xx, 404, or tombstoned).

    Bounded by ``max_keys`` attempts and ``max_duration_seconds`` wall time,
    rotating due keys by ``last_attempt_at`` so failing entries cannot starve
    newer keys and dropping long-expired entries after repeated failures.
    """
    registry = list_tracked_sandbox_keys()
    stats = {
        "tracked": len(registry),
        "due": 0,
        "revoked": 0,
        "failed": 0,
        "dropped": 0,
        "kept_active": 0,
    }
    if not registry or max_keys <= 0:
        return stats

    reference_now = _normalize_utc(now or timezone.now())
    due_items: list[tuple[str, dict[str, Any], datetime | None]] = []
    for key_id, entry in registry.items():
        revoke_requested = bool(entry.get("revoke_requested"))
        expires_at = _parse_expires_at(entry.get("expires_at"))
        is_expired = expires_at is None or expires_at <= reference_now
        if not revoke_requested and not is_expired:
            stats["kept_active"] += 1
            continue
        due_items.append((key_id, entry, expires_at))

    stats["due"] = len(due_items)
    if not due_items:
        return stats

    due_items.sort(key=_sweep_sort_key)
    clock = monotonic or time.monotonic
    started_at = clock()

    for key_id, entry, expires_at in due_items[:max_keys]:
        if max_duration_seconds > 0 and (clock() - started_at) >= max_duration_seconds:
            break
        run_id = str(entry.get("run_id") or "")
        if revoke_ephemeral_sandbox_key(run_id, key_id=key_id):
            stats["revoked"] += 1
            continue
        stats["failed"] += 1
        updated = _record_key_sweep_failure(run_id, key_id, now=reference_now)
        attempt_count = int((updated or {}).get("attempts") or 1)
        expired_for = (
            (reference_now - expires_at).total_seconds()
            if expires_at is not None
            else float(_SWEEP_DROP_GRACE_SECONDS)
        )
        if (
            attempt_count >= _SWEEP_MAX_FAILED_ATTEMPTS
            and expired_for >= _SWEEP_DROP_GRACE_SECONDS
        ):
            logger.error(
                "sandbox_ephemeral_key_sweep_dropped_expired_failure",
                run_id=run_id,
                key_id=key_id,
                attempts=attempt_count,
                expires_at=expires_at.isoformat() if expires_at is not None else None,
            )
            _remove_key_from_registry(key_id)
            stats["dropped"] += 1
    return stats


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


def extend_ephemeral_sandbox_key(
    run_id: str,
    ttl_seconds: int,
    *,
    key_id: str | None = None,
    now: datetime | None = None,
) -> datetime | None:
    """Move the gateway expiry of an ephemeral sandbox key forward (best-effort).

    Updates the key's gateway ``expires_at`` via ``PUT /-/keys/{key_id}`` and
    refreshes the local cache and sweep registry so renewed sandboxes keep
    working while unrevoked keys still expire once their run ends.
    """
    run_id_str = str(run_id)
    resolved_id = (key_id or "").strip() or _peek_key_id(run_id_str)
    if not resolved_id:
        return None

    client = _build_gateway_admin_client()
    if client is None:
        return None
    update_key = getattr(client, "update_key", None)
    if not callable(update_key):
        return None

    clamped_ttl = _clamp_ttl(ttl_seconds)
    new_expires_at = _normalize_utc(now or timezone.now()) + timedelta(
        seconds=clamped_ttl
    )

    import httpx

    from agentcc.services.gateway_client import GatewayClientError

    try:
        update_key(resolved_id, expires_at=new_expires_at)
    except (
        GatewayClientError,
        httpx.HTTPError,
        OSError,
        ValueError,
        TypeError,
        RuntimeError,
    ) as exc:
        logger.warning(
            "sandbox_ephemeral_key_extend_failed",
            run_id=run_id_str,
            key_id=resolved_id,
            error_type=type(exc).__name__,
            error_code=getattr(exc, "error_code", None),
        )
        return None

    _remember_key_id(run_id_str, resolved_id, clamped_ttl, expires_at=new_expires_at)
    return new_expires_at


def extend_ephemeral_sandbox_key_by_ref(
    conversation_id: Any,
    provider_ref: str,
    ttl_seconds: int,
    *,
    key_id: str | None = None,
    now: datetime | None = None,
) -> datetime | None:
    """Extend the ephemeral gateway key expiry for a renewed chat sandbox."""
    chat_run_id = f"chat-{conversation_id}"
    resolved_id = (
        (key_id or "").strip()
        or _peek_chat_ref_key_id(provider_ref)
        or _peek_key_id(chat_run_id)
    )
    if not resolved_id:
        return None
    new_expires_at = extend_ephemeral_sandbox_key(
        chat_run_id,
        ttl_seconds,
        key_id=resolved_id,
        now=now,
    )
    if new_expires_at is not None:
        remember_ephemeral_sandbox_key_alias(
            provider_ref,
            resolved_id,
            ttl_seconds,
        )
    return new_expires_at
