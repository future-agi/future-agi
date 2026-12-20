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


def test_stripe_commands_raise_command_error_when_errors_occur(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    # Load the real Stripe client helper before the stripe package is stubbed.
    # Imported for the first time under the stub, it fails on its
    # stripe.StripeClient annotation, so the test passed only when an earlier
    # test in the same worker had already imported it.
    import tfc.stripe_client  # noqa: F401

    mock_sub = SimpleNamespace(
        organization_id="org-err",
        stripe_customer_id_live="cus_1",
        stripe_customer_id_test="cus_1",
        stripe_subscription_id="sub_1",
        stripe_fee_subscription_id="",
    )

    fake_stripe_svc = SimpleNamespace(
        _customer_id_field=lambda: "stripe_customer_id_test",
        _has_default_payment_method=lambda cid: True,
        _ensure_payg_metered_subscription=MagicMock(
            side_effect=RuntimeError("stripe_down")
        ),
        _is_live=lambda: False,
        _default_payment_method_id=lambda cid: "pm_1",
        store_default_card_details=lambda org_id, pm: None,
    )
    fake_stripe_pkg = SimpleNamespace(
        Subscription=SimpleNamespace(
            modify=MagicMock(side_effect=RuntimeError("stripe_modify_failed"))
        ),
        PaymentMethod=SimpleNamespace(retrieve=lambda pm_id: {}),
    )
    monkeypatch.setitem(sys.modules, "stripe", fake_stripe_pkg)
    monkeypatch.setitem(
        sys.modules,
        "ee.cloud",
        SimpleNamespace(),
    )
    monkeypatch.setitem(
        sys.modules,
        "ee.cloud.billing",
        SimpleNamespace(),
    )
    monkeypatch.setitem(
        sys.modules,
        "ee.cloud.billing.stripe_service",
        SimpleNamespace(StripeService=fake_stripe_svc),
    )

    fake_qs = MagicMock()
    fake_qs.exclude.return_value = fake_qs
    fake_qs.filter.return_value = fake_qs
    fake_qs.iterator.return_value = [mock_sub]

    import ee.usage.models.usage as usage_models

    monkeypatch.setattr(usage_models.OrganizationSubscription, "objects", fake_qs)

    with pytest.raises(CommandError, match="1 error"):
        call_command("backfill_payg_metered_subscriptions")

    with pytest.raises(CommandError, match="1 error"):
        call_command("switch_stripe_collection_method")
