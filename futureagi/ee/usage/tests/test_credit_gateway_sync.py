"""Tests for OME-2226 (granted credit -> gateway sync) & OME-2052 guards against REAL Redis."""

from __future__ import annotations

import os
from uuid import uuid4

import pytest
import redis

from ee.usage.services.credit_gateway_sync import (
    MAX_CREDIT_SYNC_BATCH,
    CreditGatewaySyncService,
    OrgCreditPushItem,
    assert_invoice_belongs_to_org,
    is_auto_reload_available,
    require_non_stub_tool_charge,
)


def _real_redis_or_skip():
    url = os.environ.get("REDIS_URL", "redis://127.0.0.1:6379/14")
    client = redis.Redis.from_url(url, decode_responses=False)
    try:
        client.ping()
    except Exception as exc:
        pytest.skip(f"Real Redis unavailable: {exc}")
    return client


def test_monotonic_org_credit_push_and_bounded_sweep():
    redis_client = _real_redis_or_skip()
    svc = CreditGatewaySyncService(redis_client)
    org_id = f"org-sync-test-{uuid4().hex[:8]}"
    hash_key = f"credits:org:{org_id}"
    redis_client.delete(hash_key)

    try:
        r1 = svc.push_org_credits(org_id, granted_total_micros=25_000_000, version=1)
        assert r1.applied is True
        assert r1.granted_total_micros == 25_000_000
        assert r1.version == 1
        # Verify exact Redis hash schema matching agentcc-gateway org_sync.go
        assert int(redis_client.hget(hash_key, "granted_micros")) == 25_000_000
        assert int(redis_client.hget(hash_key, "version")) == 1

        # Stale version must never roll back granted credits.
        stale = svc.push_org_credits(org_id, granted_total_micros=5_000_000, version=0)
        assert stale.applied is False
        assert stale.granted_total_micros == 25_000_000
        assert stale.version == 1

        # Higher version applies monotonically.
        r2 = svc.push_org_credits(org_id, granted_total_micros=50_000_000, version=2)
        assert r2.applied is True
        assert r2.granted_total_micros == 50_000_000
        assert int(redis_client.hget(hash_key, "granted_micros")) == 50_000_000
        assert int(redis_client.hget(hash_key, "version")) == 2

        # Bounded batch sweep respects MAX_CREDIT_SYNC_BATCH (100M+ scale safety #4178).
        prefix = f"org-batch-{uuid4().hex[:6]}"
        acked = []
        items = [
            OrgCreditPushItem(f"{prefix}-{i}", 1_000_000, 1)
            for i in range(MAX_CREDIT_SYNC_BATCH + 25)
        ]
        res = svc.sweep_pending_pushes(
            items, on_ack=acked.append, batch_limit=MAX_CREDIT_SYNC_BATCH + 100
        )
        assert len(res) == MAX_CREDIT_SYNC_BATCH
        assert len(acked) == MAX_CREDIT_SYNC_BATCH
        # Clean up batch keys
        for it in acked:
            redis_client.delete(f"credits:org:{it.org_id}")
    finally:
        redis_client.delete(hash_key)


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
