"""Tests for OME-2226 (granted credit -> gateway sync) & OME-2052 guards."""

from __future__ import annotations

import pytest

from ee.usage.services.credit_gateway_sync import (
    MAX_CREDIT_SYNC_BATCH,
    CreditGatewaySyncService,
    OrgCreditPushItem,
    assert_invoice_belongs_to_org,
    is_auto_reload_available,
    require_non_stub_tool_charge,
)


class _FakeEvalRedis:
    def __init__(self):
        self.data = {}

    def eval(self, _script, _numkeys, grant_key, ver_key, new_total_s, new_ver_s):
        new_total = int(new_total_s)
        new_ver = int(new_ver_s)
        cur_ver = int(self.data.get(ver_key, 0))
        cur_total = int(self.data.get(grant_key, 0))
        if new_ver < cur_ver or (new_ver == cur_ver and new_total <= cur_total):
            return [0, cur_total, cur_ver]
        self.data[grant_key] = new_total
        self.data[ver_key] = new_ver
        return [1, new_total, new_ver]


def test_monotonic_org_credit_push_and_bounded_sweep():
    redis_client = _FakeEvalRedis()
    svc = CreditGatewaySyncService(redis_client)

    r1 = svc.push_org_credits("org-1", granted_total_micros=25_000_000, version=1)
    assert r1.applied is True
    assert r1.granted_total_micros == 25_000_000
    assert r1.version == 1

    # Stale version must never roll back granted credits.
    stale = svc.push_org_credits("org-1", granted_total_micros=5_000_000, version=0)
    assert stale.applied is False
    assert stale.granted_total_micros == 25_000_000
    assert stale.version == 1

    # Higher version applies monotonically.
    r2 = svc.push_org_credits("org-1", granted_total_micros=50_000_000, version=2)
    assert r2.applied is True
    assert r2.granted_total_micros == 50_000_000

    # Bounded batch sweep respects MAX_CREDIT_SYNC_BATCH (100M+ scale safety #4178).
    acked = []
    items = [
        OrgCreditPushItem(f"org-{i}", 1_000_000, 1)
        for i in range(MAX_CREDIT_SYNC_BATCH + 25)
    ]
    res = svc.sweep_pending_pushes(
        items, on_ack=acked.append, batch_limit=MAX_CREDIT_SYNC_BATCH + 100
    )
    assert len(res) == MAX_CREDIT_SYNC_BATCH
    assert len(acked) == MAX_CREDIT_SYNC_BATCH


def test_auto_reload_fail_closed_invoice_org_and_no_zero_stub():
    assert is_auto_reload_available(env={}) is False
    assert (
        is_auto_reload_available(env={"BILLING_V2_AUTO_RELOAD_ENABLED": "false"})
        is False
    )
    assert (
        is_auto_reload_available(env={"BILLING_V2_AUTO_RELOAD_ENABLED": "true"}) is True
    )

    assert_invoice_belongs_to_org("org-a", "org-a")
    with pytest.raises(PermissionError, match="invoice_org_mismatch"):
        assert_invoice_belongs_to_org("org-a", "org-b")

    assert require_non_stub_tool_charge(5000, tool_id="exa") == 5000
    assert require_non_stub_tool_charge(0, tool_id="sec-edgar", free_tool=True) == 0
    with pytest.raises(ValueError, match="stub"):
        require_non_stub_tool_charge(0, tool_id="exa", free_tool=False)
    with pytest.raises(ValueError, match="missing"):
        require_non_stub_tool_charge(None, tool_id="exa")
