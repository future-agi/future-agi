"""Unit tests for managed-settlement billing Redis guard and stuck-outbox R4 alarm."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import redis
from django.test import override_settings
from structlog.testing import capture_logs

from ee.usage.services import managed_settlement as ms
from ee.usage.services import reconcile


@pytest.mark.unit
@override_settings(
    AGENTCC_BILLING_REDIS_URL="",
    AGENTCC_BILLING_REDIS_REQUIRED=True,
    REDIS_URL="redis://localhost:6379/0",
)
def test_billing_redis_url_refuses_when_unset() -> None:
    with (
        capture_logs() as logs,
        pytest.raises(ms.BillingRedisConfigError, match="AGENTCC_BILLING_REDIS_URL"),
    ):
        ms.billing_redis_url()

    assert any(
        r["event"] == "managed_settlement_billing_redis_unconfigured"
        and r["log_level"] == "error"
        for r in logs
    )


@pytest.mark.unit
@override_settings(
    AGENTCC_BILLING_REDIS_URL="redis://localhost:6379/0",
    REDIS_URL="redis://localhost:6379/0",
    AGENTCC_BILLING_REDIS_ALLOW_SHARED=False,
)
def test_billing_redis_url_refuses_when_pointing_at_shared_redis() -> None:
    with (
        capture_logs() as logs,
        pytest.raises(ms.BillingRedisConfigError, match="REDIS_URL"),
    ):
        ms.billing_redis_url()

    assert any(
        r["event"] == "managed_settlement_billing_redis_shared"
        and r["log_level"] == "error"
        for r in logs
    )


@pytest.mark.unit
@override_settings(
    AGENTCC_BILLING_REDIS_URL="redis://billing-redis:6379/1",
    REDIS_URL="redis://localhost:6379/0",
)
def test_billing_redis_url_accepts_dedicated_url() -> None:
    assert ms.billing_redis_url() == "redis://billing-redis:6379/1"


@pytest.mark.unit
@override_settings(
    AGENTCC_BILLING_REDIS_URL="redis://billing-redis:6379/1",
    AGENTCC_BILLING_REDIS_REQUIRED=False,
    REDIS_URL="redis://localhost:6379/0",
)
def test_drain_refuses_evicting_redis_maxmemory_policy() -> None:
    fake_client = MagicMock()
    fake_client.config_get.return_value = {"maxmemory-policy": "allkeys-lru"}

    run = ms._Run(fake_client, deadline=float("inf"))
    with (
        capture_logs() as logs,
        pytest.raises(ms.BillingRedisEvictableError, match="allkeys-lru"),
    ):
        run.check_redis_policy()

    evict_logs = [r for r in logs if r["event"] == "managed_settlement_redis_evictable"]
    assert len(evict_logs) == 1
    assert evict_logs[0]["log_level"] == "error"
    assert evict_logs[0]["maxmemory_policy"] == "allkeys-lru"


@pytest.mark.unit
@pytest.mark.parametrize(
    "overrides, enforced",
    [
        # The default single-host install: no billing URL, shared Redis fallback.
        ({"AGENTCC_BILLING_REDIS_URL": ""}, False),
        ({"AGENTCC_BILLING_REDIS_URL": "redis://billing-redis:6379/1"}, True),
        (
            {
                "AGENTCC_BILLING_REDIS_URL": "redis://LOCALHOST:6379",
                "AGENTCC_BILLING_REDIS_ALLOW_SHARED": True,
            },
            False,
        ),
        (
            {"AGENTCC_BILLING_REDIS_URL": "", "AGENTCC_BILLING_REDIS_REQUIRED": True},
            True,
        ),
    ],
)
def test_noeviction_is_enforced_only_for_a_dedicated_or_required_billing_redis(
    overrides, enforced
) -> None:
    base = {
        "REDIS_URL": "redis://localhost:6379/0",
        "AGENTCC_BILLING_REDIS_REQUIRED": False,
        "AGENTCC_BILLING_REDIS_ALLOW_SHARED": False,
    }
    with override_settings(**{**base, **overrides}), capture_logs() as logs:
        assert ms.enforce_billing_redis_noeviction() is enforced
    assert logs == []


@pytest.mark.unit
@override_settings(
    AGENTCC_BILLING_REDIS_URL="",
    AGENTCC_BILLING_REDIS_REQUIRED=False,
    REDIS_URL="redis://localhost:6379/0",
)
def test_shared_fallback_evicting_redis_alarms_without_raising() -> None:
    fake_client = MagicMock()
    fake_client.config_get.return_value = {"maxmemory-policy": "allkeys-lru"}
    fake_client.set.side_effect = [True, None]  # alarm due, then already raised

    run = ms._Run(fake_client, deadline=float("inf"))
    with capture_logs() as logs:
        run.check_redis_policy()
        run.check_redis_policy()

    alarms = [r for r in logs if r["event"] == "managed_settlement_redis_evictable"]
    assert len(alarms) == 1
    assert alarms[0]["log_level"] == "error"
    assert alarms[0]["billing_redis"] == "shared"
    assert alarms[0]["maxmemory_policy"] == "allkeys-lru"


@pytest.mark.unit
def test_drain_allows_noeviction_and_warns_when_config_get_refused() -> None:
    fake_client = MagicMock()
    fake_client.config_get.return_value = {"maxmemory-policy": "noeviction"}
    run = ms._Run(fake_client, deadline=float("inf"))
    with capture_logs() as logs:
        run.check_redis_policy()
    assert not any(r["event"] == "managed_settlement_redis_evictable" for r in logs)

    restricted_client = MagicMock()
    restricted_client.config_get.side_effect = redis.ResponseError("unknown command")
    restricted_client.set.return_value = True
    run_restricted = ms._Run(restricted_client, deadline=float("inf"))
    with capture_logs() as logs:
        run_restricted.check_redis_policy()
    assert any(
        r["event"] == "managed_settlement_redis_policy_unknown"
        and r["log_level"] == "warning"
        for r in logs
    )


def _fake_org_and_account():
    org = SimpleNamespace(pk="org-1")
    account = SimpleNamespace(
        gateway_push_state="ok",
        gateway_acked_version=3,
        version=3,
        promo_balance_micros=0,
        commit_balance_micros=0,
        purchased_balance_micros=100_000_000,
        debt_micros=0,
    )
    return org, account


@pytest.mark.unit
def test_check_i11_alarms_when_outbox_pending_exceeds_lag_threshold() -> None:
    org, account = _fake_org_and_account()
    gateway_state = {
        "outbox_pending": 4,
        "outbox_oldest_age_ms": 600_000,
        "spent_micros": 1_000_000,
    }
    with (
        patch("ee.usage.services.reconcile._account", return_value=account),
        patch(
            "ee.usage.services.reconcile._sums",
            return_value={"F": 100_000_000, "P": 0, "S": 1_000_000},
        ),
        capture_logs() as logs,
    ):
        res = reconcile.check_i11(org, gateway_state)

    assert res.ok is False
    assert res.name == "I11"
    assert any("lag_ms=600000" in f for f in res.failures)
    assert any(
        r["event"] == "reconcile_outbox_stuck" and r["log_level"] == "error"
        for r in logs
    )


@pytest.mark.unit
def test_check_i11_alarms_when_unsettled_delta_exceeds_tolerance() -> None:
    org, account = _fake_org_and_account()
    gateway_state = {
        "outbox_pending": 2,
        "outbox_oldest_age_ms": 1_000,
        "spent_micros": 25_000_000,
    }
    with (
        patch("ee.usage.services.reconcile._account", return_value=account),
        patch(
            "ee.usage.services.reconcile._sums",
            return_value={"F": 100_000_000, "P": 0, "S": 5_000_000},
        ),
        capture_logs() as logs,
    ):
        res = reconcile.check_i11(org, gateway_state)

    assert res.ok is False
    assert any("unsettled spend delta 20000000" in f for f in res.failures)
    assert any(r["event"] == "reconcile_outbox_stuck" for r in logs)


@pytest.mark.unit
def test_check_i11_allows_small_fresh_in_flight_outbox_without_false_alarm() -> None:
    org, account = _fake_org_and_account()
    gateway_state = {
        "outbox_pending": 2,
        "outbox_oldest_age_ms": 5_000,
        "spent_micros": 5_500_000,
    }
    with (
        patch("ee.usage.services.reconcile._account", return_value=account),
        patch(
            "ee.usage.services.reconcile._sums",
            return_value={"F": 100_000_000, "P": 0, "S": 5_000_000},
        ),
    ):
        res = reconcile.check_i11(org, gateway_state)

    assert res.ok is True
    assert res.failures == ()


@pytest.mark.unit
@pytest.mark.parametrize(
    "cloud_deployment, levels",
    [
        # Cloud: the setting is missing by mistake, an error on every run.
        ("US", ["error", "error", "error"]),
        ("eu", ["error", "error", "error"]),
        # Self-hosted: one Redis on purpose, one warning per process.
        ("", ["warning"]),
        ("false", ["warning"]),
    ],
)
def test_billing_redis_url_reports_the_shared_fallback(
    monkeypatch, cloud_deployment, levels
) -> None:
    monkeypatch.setattr(ms, "_shared_fallback_warned", False)
    with (
        override_settings(
            AGENTCC_BILLING_REDIS_URL="",
            AGENTCC_BILLING_REDIS_REQUIRED=False,
            CLOUD_DEPLOYMENT=cloud_deployment,
            REDIS_URL="redis://localhost:6379/0",
        ),
        patch.dict("os.environ", {"AGENTCC_REDIS_DB": ""}, clear=False),
        capture_logs() as logs,
    ):
        urls = {ms.billing_redis_url() for _ in range(3)}

    assert urls == {"redis://localhost:6379/0"}
    assert [
        r["log_level"]
        for r in logs
        if r["event"] == "managed_settlement_billing_redis_unconfigured_fallback"
    ] == levels


@pytest.mark.unit
@override_settings(
    AGENTCC_BILLING_REDIS_URL="redis://localhost:6379",
    REDIS_URL="redis://localhost:6379/0",
    AGENTCC_BILLING_REDIS_ALLOW_SHARED=False,
)
def test_billing_redis_url_refuses_equivalent_shared_url_variants() -> None:
    with (
        capture_logs() as logs,
        pytest.raises(ms.BillingRedisConfigError, match="REDIS_URL"),
    ):
        ms.billing_redis_url()

    assert any(
        r["event"] == "managed_settlement_billing_redis_shared"
        and r["log_level"] == "error"
        for r in logs
    )


@pytest.mark.unit
@override_settings(
    AGENTCC_BILLING_REDIS_URL="redis://localhost:6379/0",
    REDIS_URL="redis://localhost:6379/0",
    AGENTCC_BILLING_REDIS_ALLOW_SHARED=True,
)
def test_billing_redis_url_allows_shared_when_explicitly_opted_in() -> None:
    assert ms.billing_redis_url() == "redis://localhost:6379/0"


@pytest.mark.unit
def test_check_i11_alarms_when_outbox_pending_exceeds_backlog_limit() -> None:
    org, account = _fake_org_and_account()
    gateway_state = {
        "outbox_pending": 150,
        "outbox_oldest_age_ms": 1_000,
    }
    with (
        patch("ee.usage.services.reconcile._account", return_value=account),
        patch("ee.usage.services.reconcile._sums") as mock_sums,
        capture_logs() as logs,
    ):
        res = reconcile.check_i11(org, gateway_state)

    mock_sums.assert_not_called()
    assert res.ok is False
    assert any("backlog exceeded: pending=150 > 100" in f for f in res.failures)
    assert any(
        r["event"] == "reconcile_outbox_stuck" and r["log_level"] == "error"
        for r in logs
    )


@pytest.mark.unit
@override_settings(
    AGENTCC_BILLING_REDIS_URL="",
    AGENTCC_BILLING_REDIS_REQUIRED=False,
    CLOUD_DEPLOYMENT="US",
    REDIS_URL="redis://redis:6379/0?db=0&ssl=true",
)
def test_billing_redis_url_fallback_honors_agentcc_redis_db() -> None:
    with (
        patch.dict("os.environ", {"AGENTCC_REDIS_DB": "6"}, clear=False),
        capture_logs() as logs,
    ):
        url = ms.billing_redis_url()

    assert url == "redis://redis:6379/6?ssl=true"
    assert any(
        r["event"] == "managed_settlement_billing_redis_unconfigured_fallback"
        and r["log_level"] == "error"
        for r in logs
    )


@pytest.mark.unit
@override_settings(
    AGENTCC_BILLING_REDIS_URL="",
    AGENTCC_BILLING_REDIS_REQUIRED=False,
    REDIS_URL="redis://redis:6379/0",
)
def test_billing_redis_url_fallback_ignores_invalid_agentcc_redis_db() -> None:
    for bad in ("-1", "not-a-number"):
        with patch.dict("os.environ", {"AGENTCC_REDIS_DB": bad}, clear=False):
            assert ms.billing_redis_url() == "redis://redis:6379/0"
