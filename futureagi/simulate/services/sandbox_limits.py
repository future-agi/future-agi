from __future__ import annotations

from collections.abc import Iterable
from typing import Protocol
from uuid import UUID

import structlog
from django.conf import settings

from simulate.services.hosted_harness import HostedHarnessError
from tfc.ee_gating import is_oss

logger = structlog.get_logger(__name__)

# Used when the plan lookup fails: the smallest plan's cap, so a billing outage
# never hands an organization more than it could have bought.
_LOOKUP_FAILED_ORG_LIMIT = 2


class OrgSandboxLimitDisabled(HostedHarnessError):
    def __init__(self, organization_id: UUID | str) -> None:
        super().__init__(
            "org_sandbox_limit_disabled",
            "Hosted sandbox capacity is disabled for this organization.",
            status_code=403,
            retryable=False,
        )
        self.organization_id = str(organization_id)


class OrgJobLimitResolver(Protocol):
    def get_org_hosted_job_limit(self, organization_id: UUID) -> int | None:
        """Concurrent-job cap for the org's plan.

        ``None`` means none is configured, ``-1`` unlimited and ``0`` disabled.
        """
        ...


class NullOrgJobLimitResolver:
    def get_org_hosted_job_limit(self, organization_id: UUID) -> int | None:
        del organization_id
        return None


_RESOLVER_STATE: dict[str, OrgJobLimitResolver] = {
    "resolver": NullOrgJobLimitResolver()
}


def register_org_job_limit_resolver(resolver: OrgJobLimitResolver) -> None:
    _RESOLVER_STATE["resolver"] = resolver


def get_org_job_limit_resolver() -> OrgJobLimitResolver:
    return _RESOLVER_STATE["resolver"]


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


def _plan_job_limit(organization_id: UUID) -> int | None:
    """The plan's cap, with unlimited expressed as the platform limit."""
    try:
        limit = _RESOLVER_STATE["resolver"].get_org_hosted_job_limit(organization_id)
    except Exception:
        logger.exception(
            "sandbox_org_job_limit_resolve_failed",
            organization_id=str(organization_id),
        )
        return min(_LOOKUP_FAILED_ORG_LIMIT, default_org_hosted_job_limit())
    if limit is not None and limit < 0:
        return effective_platform_limit()
    return limit


def resolve_org_hosted_job_limit(organization_id: UUID | str) -> int:
    org_uuid = (
        organization_id
        if isinstance(organization_id, UUID)
        else UUID(str(organization_id))
    )
    limit = org_limit_overrides().get(str(org_uuid).lower())
    if limit is None and not is_oss():
        limit = _plan_job_limit(org_uuid)
    if limit is None:
        limit = default_org_hosted_job_limit()
    if limit <= 0:
        raise OrgSandboxLimitDisabled(org_uuid)
    return min(limit, effective_platform_limit())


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
