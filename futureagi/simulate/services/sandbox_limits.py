from __future__ import annotations

import threading
import time
from collections.abc import Iterable
from typing import Protocol
from uuid import UUID

import structlog
from django.conf import settings
from django.core.cache import cache

from simulate.services.hosted_harness import HostedHarnessError
from tfc.ee_gating import is_oss

logger = structlog.get_logger(__name__)

_PLAN_CACHE_TTL_SECONDS = 60.0
_CACHE_KEY_PREFIX = "sandbox:org_plan_tier:"
_CACHE_LOCK = threading.Lock()
_PLAN_CACHE: dict[str, tuple[float, str | None]] = {}


class OrgSandboxLimitDisabled(HostedHarnessError):
    def __init__(self, organization_id: UUID | str) -> None:
        super().__init__(
            "org_sandbox_limit_disabled",
            "Hosted sandbox capacity is disabled for this organization.",
            status_code=403,
            retryable=False,
        )
        self.organization_id = str(organization_id)


class OrgPlanTierResolver(Protocol):
    def get_org_plan_tier(self, organization_id: UUID) -> str | None: ...


class NullOrgPlanTierResolver:
    def get_org_plan_tier(self, organization_id: UUID) -> str | None:
        del organization_id
        return None


_RESOLVER_STATE: dict[str, OrgPlanTierResolver] = {
    "resolver": NullOrgPlanTierResolver()
}


def register_org_plan_tier_resolver(resolver: OrgPlanTierResolver) -> None:
    _RESOLVER_STATE["resolver"] = resolver


def get_org_plan_tier_resolver() -> OrgPlanTierResolver:
    return _RESOLVER_STATE["resolver"]


def clear_plan_tier_cache(organization_id: UUID | str | None = None) -> None:
    with _CACHE_LOCK:
        if organization_id is not None:
            keys = [str(organization_id).lower()]
            _PLAN_CACHE.pop(keys[0], None)
        else:
            keys = list(_PLAN_CACHE.keys())
            _PLAN_CACHE.clear()
    for key in keys:
        try:
            cache.delete(f"{_CACHE_KEY_PREFIX}{key}")
        except Exception:
            logger.warning(
                "sandbox_plan_tier_cache_delete_failed",
                organization_id=key,
                exc_info=True,
            )


def provider_concurrent_limit() -> int:
    return max(
        1, int(getattr(settings, "HOSTED_SANDBOX_PROVIDER_CONCURRENT_LIMIT", 100))
    )


def platform_headroom_percent() -> int:
    raw = int(getattr(settings, "HOSTED_SANDBOX_PLATFORM_HEADROOM_PERCENT", 10))
    return max(0, min(50, raw))


def effective_platform_limit() -> int:
    limit = provider_concurrent_limit()
    pct = platform_headroom_percent()
    return max(1, (limit * (100 - pct)) // 100)


def default_org_hosted_job_limit() -> int:
    return max(1, int(getattr(settings, "HOSTED_SANDBOX_MAX_JOBS_PER_ORG_DEFAULT", 5)))


def max_jobs_by_plan() -> dict[str, int]:
    raw = getattr(
        settings,
        "HOSTED_SANDBOX_MAX_JOBS_BY_PLAN",
        {"free": 2, "pro": 5, "growth": 10, "enterprise": 20},
    )
    if not isinstance(raw, dict):
        return {"free": 2, "pro": 5, "growth": 10, "enterprise": 20}
    return {str(k).strip().lower(): int(v) for k, v in raw.items()}


def org_limit_overrides() -> dict[str, int]:
    raw = getattr(settings, "HOSTED_SANDBOX_ORG_LIMIT_OVERRIDES", {})
    if not isinstance(raw, dict):
        return {}
    return {str(k).strip().lower(): int(v) for k, v in raw.items()}


def wait_poll_bounds() -> tuple[int, int]:
    lo = max(1, int(getattr(settings, "HOSTED_SANDBOX_WAIT_POLL_MIN_SECONDS", 5)))
    hi = max(lo, int(getattr(settings, "HOSTED_SANDBOX_WAIT_POLL_MAX_SECONDS", 15)))
    return lo, hi


def max_wait_seconds() -> int:
    return max(1, int(getattr(settings, "HOSTED_SANDBOX_MAX_WAIT_SECONDS", 900)))


def alert_queue_length_threshold() -> int:
    return max(1, int(getattr(settings, "HOSTED_SANDBOX_ALERT_QUEUE_LENGTH", 20)))


def alert_oldest_wait_seconds_threshold() -> int:
    return max(
        1, int(getattr(settings, "HOSTED_SANDBOX_ALERT_OLDEST_WAIT_SECONDS", 600))
    )


def alert_cooldown_seconds() -> int:
    return max(1, int(getattr(settings, "HOSTED_SANDBOX_ALERT_COOLDOWN_SECONDS", 900)))


def _conservative_floor() -> int:
    plans = max_jobs_by_plan()
    positive = [v for v in plans.values() if v > 0]
    if positive:
        return min(positive)
    return default_org_hosted_job_limit()


def _cached_org_plan_tier(organization_id: UUID) -> tuple[bool, str | None]:
    """Return (resolved_ok, tier) using short-lived in-process + Django cache."""
    key = str(organization_id).lower()
    now = time.monotonic()
    with _CACHE_LOCK:
        entry = _PLAN_CACHE.get(key)
        if entry is not None and entry[0] > now:
            return True, entry[1]

    cache_key = f"{_CACHE_KEY_PREFIX}{key}"
    try:
        cached = cache.get(cache_key)
    except Exception:
        logger.warning(
            "sandbox_plan_tier_cache_read_failed",
            organization_id=key,
            exc_info=True,
        )
        cached = None
    if isinstance(cached, dict) and "tier" in cached:
        tier = cached["tier"]
        with _CACHE_LOCK:
            _PLAN_CACHE[key] = (now + _PLAN_CACHE_TTL_SECONDS, tier)
        return True, tier

    try:
        tier = _RESOLVER_STATE["resolver"].get_org_plan_tier(organization_id)
    except Exception:
        logger.exception(
            "sandbox_org_plan_tier_resolve_failed",
            organization_id=key,
        )
        return False, None

    normalized = str(tier).strip().lower() if tier else None
    with _CACHE_LOCK:
        _PLAN_CACHE[key] = (now + _PLAN_CACHE_TTL_SECONDS, normalized)
    try:
        cache.set(cache_key, {"tier": normalized}, timeout=int(_PLAN_CACHE_TTL_SECONDS))
    except Exception:
        logger.warning(
            "sandbox_plan_tier_cache_write_failed",
            organization_id=key,
            exc_info=True,
        )
    return True, normalized


def resolve_org_hosted_job_limit(organization_id: UUID | str) -> int:
    org_uuid = (
        organization_id
        if isinstance(organization_id, UUID)
        else UUID(str(organization_id))
    )
    platform_limit = effective_platform_limit()
    overrides = org_limit_overrides()
    override_key = str(org_uuid).lower()
    if override_key in overrides:
        limit = overrides[override_key]
        if limit <= 0:
            raise OrgSandboxLimitDisabled(org_uuid)
        return min(limit, platform_limit)

    if not is_oss():
        ok, tier = _cached_org_plan_tier(org_uuid)
        if not ok:
            return min(_conservative_floor(), platform_limit)
        if tier:
            plans = max_jobs_by_plan()
            if tier in plans:
                limit = plans[tier]
                if limit <= 0:
                    raise OrgSandboxLimitDisabled(org_uuid)
                return min(limit, platform_limit)

    limit = default_org_hosted_job_limit()
    if limit <= 0:
        raise OrgSandboxLimitDisabled(org_uuid)
    return min(limit, platform_limit)


def pre_resolve_org_limits(
    organization_ids: Iterable[UUID | str | None],
    *,
    strict_org_id: UUID | str | None = None,
) -> dict[UUID, int]:
    """Batch-resolve org limits outside the admission advisory lock."""
    strict_uuid = (
        strict_org_id
        if isinstance(strict_org_id, UUID)
        else (UUID(str(strict_org_id)) if strict_org_id is not None else None)
    )
    resolved: dict[UUID, int] = {}
    seen: set[UUID] = set()
    for raw in organization_ids:
        if raw is None:
            continue
        org_uuid = raw if isinstance(raw, UUID) else UUID(str(raw))
        if org_uuid in seen:
            continue
        seen.add(org_uuid)
        try:
            resolved[org_uuid] = resolve_org_hosted_job_limit(org_uuid)
        except OrgSandboxLimitDisabled:
            if strict_uuid is not None and org_uuid == strict_uuid:
                raise
            resolved[org_uuid] = 0
    return resolved
