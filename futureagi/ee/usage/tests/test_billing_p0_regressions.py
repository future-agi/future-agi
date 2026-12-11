"""Regression tests for W29 Billing P0/P1/P2 fixes in future-agi:
- OME-1817: Entitlements.get_retention_days normalizes 'simulation_recordings' -> 'sim_recordings'
- OME-1818 (C0763): get_org_custom_billing_summary reports effective status 'expired' when past contract_end_date
- OME-1816: Helm collector template aligns FI_AUTH_REDIS_DB with hosted billing DB
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from ee.usage.models.custom_billing import ContractStatusChoices
from ee.usage.services.entitlements import Entitlements
from ee.usage.services.scoped_credits import get_org_custom_billing_summary

REPO_ROOT = Path(__file__).resolve().parents[4]


def test_entitlements_get_retention_days_normalizes_simulation_recordings():
    seen_features: list[str] = []

    def _fake_get_limit(org_id, feature, **kwargs):
        seen_features.append(feature)
        return 90 if feature == "retention_sim_recordings_days" else 0

    with (
        patch("django.apps.apps.is_installed", return_value=True),
        patch.object(Entitlements, "get_limit", side_effect=_fake_get_limit),
    ):
        assert Entitlements.get_retention_days("org-biz", "simulation_recordings") == 90
        assert Entitlements.get_retention_days("org-biz", "sim_recordings") == 90

    assert seen_features == [
        "retention_sim_recordings_days",
        "retention_sim_recordings_days",
    ]


def test_custom_billing_summary_reports_expired_status_when_past_end_date():
    fake_invoices_qs = MagicMock()
    fake_invoices_qs.all.return_value.order_by.return_value.__getitem__.return_value = []
    fake_contract = SimpleNamespace(
        plan_key="enterprise",
        plan_display_name="Initech Enterprise",
        status=ContractStatusChoices.ACTIVE,
        billing_cadence="quarterly",
        billing_cycle_months=3,
        contract_price_usd=11250,
        payment_rail="mercury_bank_transfer",
        get_payment_rail_display=lambda: "Direct Bank Transfer (Mercury)",
        wire_instructions="",
        contract_start_date=date(2025, 12, 10),
        contract_end_date=date(2026, 12, 9),
        next_invoice_date=None,
        allow_self_serve_addons=False,
        allow_plan_change=False,
        effective_custom_limits=lambda: {"workspaces_limit": 2},
        invoices=fake_invoices_qs,
    )

    fake_contract_qs = MagicMock()
    fake_contract_qs.prefetch_related.return_value.first.return_value = fake_contract

    fake_grants_qs = MagicMock()
    fake_grants_qs.order_by.return_value = []

    with (
        patch(
            "ee.usage.services.scoped_credits.OrganizationBillingContract.objects.filter",
            return_value=fake_contract_qs,
        ),
        patch(
            "ee.usage.services.scoped_credits.ScopedCreditGrant.objects.filter",
            return_value=fake_grants_qs,
        ),
    ):
        summary = get_org_custom_billing_summary(
            SimpleNamespace(id="org-initech"),
            now=datetime(2026, 12, 10, 12, 0, tzinfo=UTC),
        )

    cc = summary["custom_contract"]
    assert cc["active"] is False
    assert cc["expired"] is True
    assert cc["status"] == ContractStatusChoices.EXPIRED
    assert cc["custom_limits"] == {}


def test_helm_collector_env_template_sets_fi_auth_redis_db_in_hosted_mode():
    tpl = (
        REPO_ROOT / "deploy" / "helm" / "futureagi" / "templates" / "_env.tpl"
    ).read_text(encoding="utf-8")
    collector_section = tpl.split('{{- define "futureagi.env.collector" -}}', 1)[1]
    assert "{{- if $v.hosted.enabled -}}" in collector_section
    assert "FI_AUTH_REDIS_DB" in collector_section
    assert "AGENTCC_REDIS_DB" in collector_section
