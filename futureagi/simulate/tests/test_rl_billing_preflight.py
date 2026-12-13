"""Tests for OME-2058: RL billing lane preflight and billing-on capped episode fixture."""

from __future__ import annotations

from decimal import Decimal

import pytest

from simulate.services.rl_billing_preflight import (
    RLBillingPreflightError,
    run_capped_rl_episode_fixture,
    run_rl_billing_preflight,
)


def test_preflight_reports_named_blockers_on_stock_oss_install():
    report = run_rl_billing_preflight(env={})
    assert report.deployment_mode == "oss"
    assert report.billing_enabled is False
    assert report.callback_ready is False
    assert report.ready is False
    assert any("billing_disabled" in b for b in report.blockers)
    assert any("callback_unconfigured" in b for b in report.blockers)
    assert any("no_allowed_models" in b for b in report.blockers)
    with pytest.raises(RLBillingPreflightError, match="billing_disabled"):
        run_rl_billing_preflight(env={}, require_ready=True)


def test_preflight_passes_when_cloud_callback_and_models_configured():
    report = run_rl_billing_preflight(
        env={
            "CLOUD_DEPLOYMENT": "DEV",
            "SIMULATE_RL_CALLBACK_URL": "https://staging.futureagi.com/simulate/callback",
            "SIMULATE_RL_ALLOWED_MODELS": "gpt-4o-mini,claude-sonnet-5",
        },
        require_ready=True,
    )
    assert report.ready is True
    assert report.deployment_mode == "cloud"
    assert report.allowed_models == ("gpt-4o-mini", "claude-sonnet-5")


def test_capped_rl_episode_fixture_handles_normal_cap_and_low_balance():
    ok = run_capped_rl_episode_fixture(
        balance_usd=Decimal("10.00"),
        max_credits=Decimal("2.00"),
        episode_model_usd=Decimal("0.40"),
        sandbox_seconds=180.0,
    )
    assert ok["admitted"] is True
    assert ok["stopped_by_cap"] is False
    assert ok["sandbox_vcpu_seconds"] == 360.0
    assert ok["sandbox_ram_gib_seconds"] == 720.0

    capped = run_capped_rl_episode_fixture(
        balance_usd=Decimal("10.00"),
        max_credits=Decimal("0.50"),
        episode_model_usd=Decimal("0.75"),
        sandbox_seconds=60.0,
    )
    assert capped["stopped_by_cap"] is True
    assert capped["reason"] == "max_credits_exceeded"

    low_bal = run_capped_rl_episode_fixture(
        balance_usd=Decimal("0.00"),
        max_credits=Decimal("1.00"),
        episode_model_usd=Decimal("0.10"),
        sandbox_seconds=30.0,
    )
    assert low_bal["admitted"] is False
    assert low_bal["status_code"] == 402
