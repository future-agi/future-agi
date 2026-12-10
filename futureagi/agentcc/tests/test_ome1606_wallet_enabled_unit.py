"""OME-1606 regression tests: Cloud wallet_enabled is True even when managed models opt-in is off."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from agentcc.serializers.managed_credits import ManagedCreditSummarySerializer
from agentcc.views import managed_credits as mc


def _fake_ledger(*, credit_total_micros: int, balance_micros: int):
    balance = SimpleNamespace(
        credit_total_micros=credit_total_micros,
        settled_spend_micros=0,
        balance_micros=balance_micros,
    )
    return SimpleNamespace(
        get_account=lambda _org: None,
        ledger_balance=lambda _org: balance,
        freeze_reason=lambda _org: "",
    )


def test_credit_summary_sets_wallet_enabled_for_cloud_org_with_managed_models_off():
    org = SimpleNamespace(pk="org-cloud-1")
    ledger = _fake_ledger(
        credit_total_micros=20_000_000,
        balance_micros=20_000_000,
    )
    with (
        patch.object(mc, "_active_config", return_value=None),
        patch.object(mc, "_gateway_account", return_value=(None, "managed_models_disabled")),
        patch.object(mc, "_balance_exhausted", return_value=False),
        patch.object(mc, "_billing_available", return_value=True),
    ):
        summary = mc.credit_summary(ledger, org)

    assert summary["enabled"] is False
    assert summary["wallet_enabled"] is True
    assert summary["billing_available"] is True
    assert summary["granted_usd"] == Decimal("20.000000")
    assert summary["available_usd"] == Decimal("20.000000")

    serialized = ManagedCreditSummarySerializer(summary).data
    assert serialized["enabled"] is False
    assert serialized["wallet_enabled"] is True


def test_credit_summary_wallet_disabled_for_self_hosted_org_with_zero_credits_and_managed_off():
    org = SimpleNamespace(pk="org-ee-1")
    ledger = _fake_ledger(credit_total_micros=0, balance_micros=0)
    with (
        patch.object(mc, "_active_config", return_value=None),
        patch.object(mc, "_gateway_account", return_value=(None, "managed_models_disabled")),
        patch.object(mc, "_balance_exhausted", return_value=True),
        patch.object(mc, "_billing_available", return_value=False),
    ):
        summary = mc.credit_summary(ledger, org)

    assert summary["enabled"] is False
    assert summary["wallet_enabled"] is False
    assert summary["billing_available"] is False
