"""Unit tests for Cloud-only Stripe billing management commands when ee.cloud is absent."""

from __future__ import annotations

import importlib
import sys

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "command_name",
    [
        "switch_stripe_collection_method",
        "backfill_payg_metered_subscriptions",
        "analyze_billing_liability",
    ],
)
def test_stripe_commands_raise_cloud_only_command_error_without_ee_cloud(
    monkeypatch, command_name: str
):
    """Self-hosted / OSS builds without ee.cloud must fail cleanly with a
    Cloud-only CommandError instead of an unhandled ModuleNotFoundError."""
    for mod in (
        "ee.cloud",
        "ee.cloud.billing",
        "ee.cloud.billing.stripe_service",
    ):
        monkeypatch.setitem(sys.modules, mod, None)

    with pytest.raises(CommandError) as exc_info:
        call_command(
            command_name, "--dry-run"
        ) if command_name != "analyze_billing_liability" else call_command(command_name)

    msg = str(exc_info.value)
    assert "Future AGI Cloud" in msg
    assert "ee.cloud" in msg
    assert command_name in msg


def test_switch_stripe_collection_method_imports_and_fails_cleanly_without_stripe(
    monkeypatch,
):
    """Module import succeeds even when the optional stripe package is absent,
    and running the command raises a Cloud-only CommandError."""
    monkeypatch.setitem(sys.modules, "stripe", None)
    monkeypatch.setitem(sys.modules, "ee.cloud", None)
    monkeypatch.setitem(sys.modules, "ee.cloud.billing", None)
    monkeypatch.setitem(sys.modules, "ee.cloud.billing.stripe_service", None)

    mod = importlib.reload(
        importlib.import_module(
            "ee.usage.management.commands.switch_stripe_collection_method"
        )
    )
    with pytest.raises(CommandError, match="Future AGI Cloud"):
        mod.Command().handle(org_id="", dry_run=True)
