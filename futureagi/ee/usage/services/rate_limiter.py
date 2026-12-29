"""Plan-aware rate limiter using Redis sliding window.

Enforces API req/min, ingestion events/min, and Epoch starts/hour based on the org's plan.
Reads limits from PlanEntitlement (via Entitlements service).

Usage:
    from ee.usage.services.rate_limiter import RateLimiter

    result = RateLimiter.check("org-123", "api")
    if not result.allowed:
        # Return 429 with Retry-After header
        return Response({"error": result.reason}, status=429,
                       headers={"Retry-After": str(result.retry_after)})
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

import structlog

from ee.usage.services.emitter import get_request_redis
from ee.usage.services.entitlements import Entitlements


def get_redis():
    """Return the request-scoped Redis client (kept under this name for cloud overlay tests)."""
    return get_request_redis()


logger = structlog.get_logger(__name__)

# Rate limit types → (PlanEntitlement feature key, window_seconds, strftime format)
RATE_LIMIT_SPECS: dict[str, tuple[str, int, str]] = {
    "api": ("api_rate_rpm", 60, "%Y%m%d%H%M"),
    "ingestion": ("ingestion_rate_epm", 60, "%Y%m%d%H%M"),
    "epoch_start": ("epoch_start_rate_per_hour", 3600, "%Y%m%d%H"),
}
RATE_LIMIT_FEATURES: dict[str, str] = {
    limit_type: spec[0] for limit_type, spec in RATE_LIMIT_SPECS.items()
}


@dataclass(frozen=True)
class RateLimitResult:
    """Result of a rate limit check."""

    allowed: bool
    reason: str = ""
    current: int = 0
    limit: int = 0
    retry_after: int = 60  # seconds


class RateLimiter:
    """Redis sliding window rate limiter."""

    @staticmethod
    def check(
        org_id: str,
        limit_type: str = "api",
        *,
        consume: bool = True,
        fallback_limit: int | None = None,
    ) -> RateLimitResult:
        """Check if this request is within rate limits.

        Args:
            org_id: Organization ID.
            limit_type: Rate limit key from ``RATE_LIMIT_SPECS``.
            consume: When False, peeks at the current counter without incrementing.
            fallback_limit: Fallback when the entitlement key is unconfigured (``None``).
                When omitted, uses ``Entitlements.get_limit()`` (treating 0 as unconfigured).

        Returns:
            RateLimitResult with allowed=True/False.
        """
        spec = RATE_LIMIT_SPECS.get(limit_type)
        if not spec:
            return RateLimitResult(allowed=True)

        feature, window_seconds, key_format = spec
        if fallback_limit is None:
            limit = Entitlements.get_limit(org_id, feature)
            if limit == -1 or limit == 0:
                return RateLimitResult(allowed=True)  # unlimited or not configured
        else:
            raw_entitlement = Entitlements.get_entitlement(org_id, feature)
            limit = (
                raw_entitlement
                if isinstance(raw_entitlement, int)
                and not isinstance(raw_entitlement, bool)
                else fallback_limit
            )
            if limit == -1:
                return RateLimitResult(allowed=True, limit=-1)

        now = datetime.now(UTC)
        elapsed_in_window = int(now.timestamp()) % window_seconds
        retry_after = max(1, window_seconds - elapsed_in_window)
        unit = "per hour" if window_seconds == 3600 else "per minute"

        if limit == 0:
            return RateLimitResult(
                allowed=False,
                reason=f"Rate limit exceeded: 0 {limit_type} requests {unit}",
                current=0,
                limit=0,
                retry_after=retry_after,
            )

        r = get_redis()
        window_key = f"rl:{org_id}:{limit_type}:{now.strftime(key_format)}"
        ttl = max(120, window_seconds * 2)

        try:
            if consume:
                current = int(r.incr(window_key))
                if current == 1:
                    r.expire(window_key, ttl)
                over_limit = current > limit
            else:
                raw_current = r.get(window_key)
                current = int(raw_current) if raw_current is not None else 0
                over_limit = current >= limit

            if over_limit:
                logger.info(
                    "rate_limited",
                    org_id=org_id,
                    limit_type=limit_type,
                    current=current,
                    limit=limit,
                )
                return RateLimitResult(
                    allowed=False,
                    reason=f"Rate limit exceeded: {limit} {limit_type} requests {unit}",
                    current=current,
                    limit=limit,
                    retry_after=retry_after,
                )

            return RateLimitResult(
                allowed=True,
                current=current,
                limit=limit,
                retry_after=retry_after if window_seconds != 60 else 60,
            )

        except Exception:
            logger.exception("rate_limit_check_failed", org_id=org_id)
            return RateLimitResult(allowed=True)  # fail open
