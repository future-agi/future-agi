"""Monotonic granted-credit bridge to agentcc-gateway + fail-closed billing guards
(OME-2226, OME-2052, #4178 100M+ scale-ready)."""

from __future__ import annotations

import os
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

import structlog

logger = structlog.get_logger(__name__)

# Bounded batch limit for 100M+ scale-readiness (#4178).
MAX_CREDIT_SYNC_BATCH = 500

# Atomic Lua matching agentcc-gateway/internal/plugins/credits/org_sync.go
# (single Redis hash ``credits:org:{org_id}`` with fields ``granted_micros`` and ``version``).
_PUSH_GRANTED_LUA = """
local key       = KEYS[1]
local new_total = tonumber(ARGV[1])
local new_ver   = tonumber(ARGV[2])

local cur_ver = tonumber(redis.call('HGET', key, 'version') or '0')
if new_ver < cur_ver then
    return {0, tonumber(redis.call('HGET', key, 'granted_micros') or '0'), cur_ver}
end
if new_ver == cur_ver then
    local cur_total = tonumber(redis.call('HGET', key, 'granted_micros') or '0')
    if new_total <= cur_total then
        return {0, cur_total, cur_ver}
    end
end
redis.call('HSET', key, 'granted_micros', tostring(new_total), 'version', tostring(new_ver))
return {1, new_total, new_ver}
"""


@dataclass(frozen=True)
class OrgCreditPushItem:
    org_id: str
    granted_total_micros: int
    version: int


@dataclass(frozen=True)
class OrgCreditPushResult:
    org_id: str
    applied: bool
    granted_total_micros: int
    version: int


def is_auto_reload_available(*, env: dict[str, str] | None = None) -> bool:
    """OME-2052 / OME-1959: Fail-closed automatic reload availability check.

    Shares the canonical switch with ``agentcc.views.managed_credits`` and
    ``ee.cloud.billing.billing_v2_views.is_auto_reload_available``.
    """
    if env is not None:
        return (env.get("BILLING_V2_AUTO_RELOAD_ENABLED") or "").strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        )
    try:
        from django.core.exceptions import ImproperlyConfigured

        from agentcc.views.managed_credits import (
            is_auto_reload_available as _canonical_available,
        )

        return bool(_canonical_available())
    except (ImportError, ImproperlyConfigured, LookupError):
        return (
            os.environ.get("BILLING_V2_AUTO_RELOAD_ENABLED") or ""
        ).strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        )


def assert_invoice_belongs_to_org(invoice_org_id: str, request_org_id: str) -> None:
    """OME-2052 item 8: Refuse cross-org invoice reads/mutations."""
    if not invoice_org_id or str(invoice_org_id) != str(request_org_id):
        raise PermissionError("invoice_org_mismatch")


def require_non_stub_tool_charge(
    charge_micros: int | None, *, tool_id: str, free_tool: bool = False
) -> int:
    """OME-2052 item 6: Reject silent $0 stub fallback charges on paid managed tools."""
    if charge_micros is None:
        raise ValueError(f"missing tool price for {tool_id}; refusing $0 stub fallback")
    if int(charge_micros) < 0:
        raise ValueError(f"negative tool charge for {tool_id}")
    if int(charge_micros) == 0 and not free_tool:
        raise ValueError(f"unexpected $0 stub charge for paid managed tool {tool_id}")
    return int(charge_micros)


class CreditGatewaySyncService:
    """Pushes monotonic granted-credit totals to the Redis hash read by agentcc-gateway."""

    def __init__(self, redis_client: Any):
        self._redis = redis_client

    @staticmethod
    def org_hash_key(org_id: str) -> str:
        return f"credits:org:{org_id}"

    @staticmethod
    def granted_key(org_id: str) -> str:
        return f"credits:org:{org_id}"

    @staticmethod
    def version_key(org_id: str) -> str:
        return f"credits:org:{org_id}"

    def push_org_credits(
        self,
        org_id: str,
        *,
        granted_total_micros: int,
        version: int,
    ) -> OrgCreditPushResult:
        if not org_id:
            raise ValueError("org_id is required")
        if granted_total_micros < 0 or version < 0:
            raise ValueError("granted_total_micros and version must be non-negative")
        raw = self._redis.eval(
            _PUSH_GRANTED_LUA,
            1,
            self.org_hash_key(org_id),
            int(granted_total_micros),
            int(version),
        )
        applied = bool(raw[0]) if raw else False
        total = int(raw[1]) if raw and len(raw) > 1 else int(granted_total_micros)
        ver = int(raw[2]) if raw and len(raw) > 2 else int(version)
        return OrgCreditPushResult(
            org_id=org_id,
            applied=applied,
            granted_total_micros=total,
            version=ver,
        )

    def push_batch(
        self,
        items: Iterable[OrgCreditPushItem],
        *,
        on_error: Callable[[OrgCreditPushItem, Exception], None] | None = None,
    ) -> list[OrgCreditPushResult]:
        batch = list(items)
        if len(batch) > MAX_CREDIT_SYNC_BATCH:
            raise ValueError(
                f"credit sync batch size {len(batch)} exceeds MAX_CREDIT_SYNC_BATCH={MAX_CREDIT_SYNC_BATCH}"
            )
        results: list[OrgCreditPushResult] = []
        for item in batch:
            try:
                results.append(
                    self.push_org_credits(
                        item.org_id,
                        granted_total_micros=item.granted_total_micros,
                        version=item.version,
                    )
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "credit_gateway_sync_item_failed",
                    org_id=item.org_id,
                    version=item.version,
                    error=str(exc),
                )
                if on_error is not None:
                    on_error(item, exc)
        return results

    def sweep_pending_pushes(
        self,
        items: Iterable[OrgCreditPushItem],
        *,
        on_ack: Callable[[OrgCreditPushItem], None] | None = None,
        batch_limit: int = MAX_CREDIT_SYNC_BATCH,
    ) -> list[OrgCreditPushResult]:
        bounded = min(max(1, int(batch_limit)), MAX_CREDIT_SYNC_BATCH)
        results: list[OrgCreditPushResult] = []
        for idx, item in enumerate(items):
            if idx >= bounded:
                break
            res = self.push_org_credits(
                item.org_id,
                granted_total_micros=item.granted_total_micros,
                version=item.version,
            )
            results.append(res)
            if on_ack is not None:
                on_ack(item)
        return results
