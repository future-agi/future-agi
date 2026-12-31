from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from django.utils import timezone

from .e2b import (
    configured_e2b_lease_ttl,
    effective_e2b_lease_ttl,
    get_sandbox_lease_expiry,
    record_sandbox_lease_expiry,
)

logger = structlog.get_logger(__name__)


def renew_active_sandbox_lease(
    provider: Any,
    sandbox: Any,
    ttl_seconds: int | None = None,
    *,
    sandbox_lease_expires_at: datetime | None = None,
    renew_margin_seconds: int | None = None,
    now: datetime | None = None,
) -> bool:
    """Best-effort bounded lease renewal during active sandbox polling (fail-open).

    Uses the sandbox's own provider lease expiry (never the attempt's overall
    run deadline). Skips renewal while remaining sandbox lease exceeds the
    renewal margin (default: half of target lease TTL) so frequent polls are
    throttled and longer leases are never shortened. Renews immediately when the
    sandbox lease expiry is unknown or within the renewal margin.
    """
    if provider is None or sandbox is None:
        return False
    if not getattr(provider, "supports_lease_renewal", True):
        return False
    renew_fn = getattr(provider, "renew_ttl", None)
    if not callable(renew_fn):
        return False
    lease_ttl = (
        effective_e2b_lease_ttl(int(ttl_seconds))
        if ttl_seconds is not None and ttl_seconds > 0
        else configured_e2b_lease_ttl()
    )
    margin = (
        max(1, min(lease_ttl, int(renew_margin_seconds)))
        if renew_margin_seconds is not None
        else max(1, lease_ttl // 2)
    )
    current = now if now is not None else timezone.now()
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    sandbox_id = str(getattr(sandbox, "id", "") or "")
    known_expiry = (
        sandbox_lease_expires_at
        if sandbox_lease_expires_at is not None
        else (get_sandbox_lease_expiry(sandbox_id) if sandbox_id else None)
    )
    if known_expiry is not None:
        exp = (
            known_expiry.replace(tzinfo=UTC)
            if known_expiry.tzinfo is None
            else known_expiry
        )
        remaining = (exp - current).total_seconds()
        if remaining >= lease_ttl or remaining > margin:
            return False
    try:
        renew_fn(sandbox, lease_ttl)
    except Exception:  # noqa: BLE001 - transient lease renewal error must not abort a healthy run
        logger.warning(
            "hosted_sandbox_lease_renew_failed",
            sandbox_id=sandbox_id,
            lease_ttl_seconds=lease_ttl,
        )
        return False
    if sandbox_id:
        record_sandbox_lease_expiry(
            sandbox_id, current + timedelta(seconds=lease_ttl), now=current
        )
    return True
