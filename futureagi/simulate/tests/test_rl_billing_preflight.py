"""RL billing lane preflight reads the settings RL admission uses."""

from __future__ import annotations

import json
from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from simulate.serializers.harness_job import HOSTED_AGENT_MODELS
from simulate.services import harness_usage
from simulate.services.rl_billing_preflight import (
    RLBillingPreflightError,
    run_rl_billing_preflight,
)

CALLBACK = "https://platform.example.test"


@pytest.fixture
def stock_oss(settings, monkeypatch):
    """A stock self-hosted install: no cloud billing and no callback URL."""
    settings.CLOUD_DEPLOYMENT = ""
    settings.HARNESS_PUBLIC_BASE_URL = ""
    settings.FI_API_PUBLIC_URL = ""
    settings.BASE_URL = "http://localhost:8000"
    monkeypatch.setattr("tfc.ee_gating.is_oss", lambda: True)
    monkeypatch.setattr(harness_usage, "is_cloud_billing_active", lambda: False)
    return settings


@pytest.fixture
def billing_ready(settings, monkeypatch):
    """Cloud billing on and the callback configured through HARNESS_PUBLIC_BASE_URL."""
    settings.CLOUD_DEPLOYMENT = "DEV"
    settings.HARNESS_PUBLIC_BASE_URL = f"{CALLBACK}/"
    monkeypatch.setattr("tfc.ee_gating.is_oss", lambda: False)
    monkeypatch.setattr(harness_usage, "is_cloud_billing_active", lambda: True)
    return settings


def test_stock_oss_names_billing_and_callback_blockers(stock_oss):
    report = run_rl_billing_preflight()

    assert report.deployment_mode == "oss"
    assert report.billing_active is False
    assert report.callback_ready is False
    assert report.supported_models == tuple(HOSTED_AGENT_MODELS)
    assert report.ready is False
    assert report.blockers[0].startswith("billing_inactive:")
    # The same error code RL run admission returns on this install.
    assert any(b.startswith("public_base_url_missing:") for b in report.blockers)
    with pytest.raises(RLBillingPreflightError, match="billing_inactive"):
        run_rl_billing_preflight(require_ready=True)


def test_self_hosted_enterprise_without_cloud_billing(stock_oss, monkeypatch):
    monkeypatch.setattr("tfc.ee_gating.is_oss", lambda: False)

    report = run_rl_billing_preflight()

    assert report.deployment_mode == "self_hosted"
    assert report.blockers[0].startswith("billing_inactive:")


def test_http_callback_is_named_invalid(stock_oss):
    stock_oss.HARNESS_PUBLIC_BASE_URL = "http://platform.example.test"

    report = run_rl_billing_preflight()

    assert report.callback_ready is False
    assert any(b.startswith("public_base_url_invalid:") for b in report.blockers)


def test_harness_public_base_url_makes_the_callback_ready(billing_ready):
    report = run_rl_billing_preflight(require_ready=True)

    assert report.ready is True
    assert report.deployment_mode == "cloud"
    assert report.billing_active is True
    assert report.callback_ready is True
    assert report.callback_url == CALLBACK
    assert report.blockers == ()


def test_command_prints_report_and_stops_on_named_blocker(stock_oss):
    out = StringIO()
    with pytest.raises(CommandError, match="public_base_url_missing"):
        call_command("rl_billing_preflight", stdout=out)

    printed = json.loads(out.getvalue())
    assert printed["deployment_mode"] == "oss"
    assert printed["billing_active"] is False
    assert printed["callback_ready"] is False
    assert printed["supported_models"] == list(HOSTED_AGENT_MODELS)
    assert printed["ready"] is False


def test_command_report_only_exits_zero(stock_oss):
    out = StringIO()
    call_command("rl_billing_preflight", report_only=True, stdout=out)

    assert json.loads(out.getvalue())["ready"] is False


def test_command_passes_on_a_ready_stack(billing_ready):
    out = StringIO()
    call_command("rl_billing_preflight", stdout=out)

    printed = json.loads(out.getvalue())
    assert printed["ready"] is True
    assert printed["callback_url"] == CALLBACK


def test_command_is_startup_safe():
    from model_hub.apps import guarded_management_command

    assert guarded_management_command(["manage.py", "rl_billing_preflight"]) is None
