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

# Atomic Lua matching agentcc-gateway/internal/plugins/credits/org_sync.go.
_PUSH_GRANTED_LUA = """
local grant_key = KEYS[1]
local ver_key   = KEYS[2]
local new_total = tonumber(ARGV[1])
local new_ver   = tonumber(ARGV[2])

local cur_ver = tonumber(redis.call(GET, ver_key) or 0)
if new_ver < cur_ver then
    return {0, tonumber(redis.call(GET, grant_key) or 0), cur_ver}
end
if new_ver == cur_ver then
    local cur_total = tonumber(redis.call(GET, grant_key) or 0)
    if new_total <= cur_total then
        return {0, cur_total, cur_ver}
    end
end
redis.call(SET, grant_key, tostring(new_total))
redis.call(SET, ver_key, tostring(new_ver))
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
    """OME-2052 / OME-1959: Fail-closed automatic reload availability check."""
    source = env if env is not None else os.environ
    return (source.get("BILLING_V2_AUTO_RELOAD_ENABLED") or "").strip().lower() in (
        "1",
        "true",
        "yes",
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
    """Pushes monotonic granted-credit totals to the Redis store read by agentcc-gateway."""

    def __init__(self, redis_client: Any):
        self._redis = redis_client

    @staticmethod
    def granted_key(org_id: str) -> str:
        return f"credits:org:{org_id}:granted_total_micros"

    @staticmethod
    def version_key(org_id: str) -> str:
        return f"credits:org:{org_id}:granted_version"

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
            2,
            self.granted_key(org_id),
            self.version_key(org_id),
            str(int(granted_total_micros)),
            str(int(version)),
        )
        applied = bool(int(raw[0]))
        return OrgCreditPushResult(
            org_id=org_id,
            applied=applied,
            granted_total_micros=int(raw[1]),
            version=int(raw[2]),
        )

    def sweep_pending_pushes(
        self,
        pending_items: Iterable[OrgCreditPushItem],
        *,
        on_ack: Callable[[OrgCreditPushResult], None] | None = None,
        batch_limit: int = MAX_CREDIT_SYNC_BATCH,
    ) -> list[OrgCreditPushResult]:
        """Bounded sweep pushing pending org grants to the gateway (#4178)."""
        cap = max(1, min(int(batch_limit), MAX_CREDIT_SYNC_BATCH))
        results: list[OrgCreditPushResult] = []
        for idx, item in enumerate(pending_items):
            if idx >= cap:
                break
            res = self.push_org_credits(
                item.org_id,
                granted_total_micros=item.granted_total_micros,
                version=item.version,
            )
            if on_ack is not None:
                on_ack(res)
            results.append(res)
        return results
