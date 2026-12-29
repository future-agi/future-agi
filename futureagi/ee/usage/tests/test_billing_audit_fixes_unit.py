"""Unit tests for billing ledger, custom contracts, scoped credits, and retention guards."""

from __future__ import annotations

import builtins
import json
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.contrib import admin
from django.core.exceptions import ValidationError

from ee.usage.admin import (
    CustomContractInvoiceAdmin,
    CustomContractInvoiceInline,
    OrganizationBillingContractAdmin,
    ScopedCreditGrantAdmin,
)
from ee.usage.models.custom_billing import (
    ContractInvoiceStatusChoices,
    ContractStatusChoices,
    CustomContractInvoice,
    OrganizationBillingContract,
    ScopedCreditGrant,
)
from ee.usage.models.retention_policy import (
    OrganizationRetentionPolicy,
    RetentionDataTypeChoices,
)
from ee.usage.services import (
    ledger_reads,
    managed_credits,
    managed_settlement,
    retention_policy,
    scoped_credits,
    tool_credit_settlement,
)


def test_ledger_balance_gateway_block_handles_missing_gateway_admin(monkeypatch):
    real_import = builtins.__import__

    def _blocked_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name.startswith("agentcc.services.gateway_admin"):
            raise ImportError("No module named 'agentcc.services.gateway_admin'")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", _blocked_import)
    block = ledger_reads._gateway_block(SimpleNamespace(pk="org-1"))
    assert block == {
        "state": "na_managed_off",
        "granted_total_micros": None,
        "granted_version": None,
        "spent_micros": None,
        "held_micros": None,
        "available_micros": None,
    }
    assert "markup_percent" not in block


def test_customer_ledger_reads_and_public_catalog_strip_markup_fields():
    assert "markup_bps" not in ledger_reads._ENTRY_COLUMNS
    entry = SimpleNamespace(
        id="00000000-0000-0000-0000-000000000001",
        kind="spend",
        amount_micros=-1000,
        occurred_at=datetime(2026, 12, 1, tzinfo=UTC),
        created_at=datetime(2026, 12, 1, tzinfo=UTC),
        product="gateway",
        dimension="managed_spend",
        quantity=Decimal("1000"),
        unit="usd_micros",
        funding="purchased",
        period="2026-12",
        late_of_period="",
        workspace_id=None,
        agent_id="",
        agent_run_id="",
        api_key_id="",
        purpose="",
        source_kind="model_call",
        source_ref="req-1",
        request_id="req-1",
        model="gpt-4o",
        markup_bps=500,
        price_catalog_version="price-catalog.v1",
        catalog_snapshot_id="snap-1",
        stripe_ref="",
        expires_at=None,
        category="",
    )
    payload = ledger_reads.entry_json(entry)
    assert "markup_bps" not in payload
    assert "markup_percent" not in payload

    contracts_dir = Path(__file__).resolve().parents[1] / "contracts"
    public_catalog = json.loads(
        (contracts_dir / "price-catalog-public-v1.schema.json").read_text()
    )
    model_pricing = public_catalog["$defs"]["ModelPricing"]
    assert "markup_bps" not in model_pricing["properties"]
    assert "tool_markup_bps" not in model_pricing["properties"]
    assert "markup_bps" not in model_pricing["required"]


def test_default_managed_settlement_markup_is_zero():
    assert managed_settlement.DEFAULT_MARKUP_BPS == 0
    assert managed_settlement.expected_markup_bps() == 0


def test_tool_credit_settlement_refuses_when_pricing_service_unavailable(monkeypatch):
    def _unavailable(*_a, **_kw):
        raise RuntimeError("Managed tool pricing service is unavailable.")

    monkeypatch.setattr(
        tool_credit_settlement, "resolve_managed_tool_rate", _unavailable
    )
    with pytest.raises(RuntimeError, match="unavailable"):
        tool_credit_settlement.settle_managed_tool_call(
            SimpleNamespace(pk="org-1"),
            event_id="evt-1",
            app_id="exa",
            tool_name="search",
            credential_type="managed",
            succeeded=True,
        )


def test_tool_credit_settlement_records_zero_debit_marker_when_fully_scoped(
    monkeypatch,
):
    org = SimpleNamespace(pk="org-1")
    fake_rate = SimpleNamespace(
        free_on_failure=True,
        markup_bps=0,
        unit="call",
        compute_call_costs=lambda _units: {
            "upstream_cost_micros": 5000,
            "billed_cost_micros": 5000,
            "markup_micros": 0,
            "markup_bps": 0,
        },
    )
    monkeypatch.setattr(
        tool_credit_settlement, "resolve_managed_tool_rate", lambda *_a: fake_rate
    )
    monkeypatch.setattr(
        tool_credit_settlement.transaction, "atomic", lambda: nullcontext()
    )
    mock_account_qs = MagicMock()
    mock_account_qs.filter.return_value.first.return_value = None
    monkeypatch.setattr(
        tool_credit_settlement.ManagedCreditAccount,
        "objects",
        SimpleNamespace(select_for_update=lambda: mock_account_qs),
    )
    mock_entry_qs = MagicMock()
    mock_entry_qs.first.return_value = None
    monkeypatch.setattr(
        tool_credit_settlement.ManagedCreditEntry,
        "objects",
        SimpleNamespace(filter=lambda **_kw: mock_entry_qs),
    )
    monkeypatch.setattr(
        tool_credit_settlement,
        "consume_scoped_credits",
        lambda *_a, **_kw: {
            "applied_micros": 5000,
            "remainder_micros": 0,
            "idempotent_replay": False,
        },
    )
    recorded: list[dict] = []

    def _fake_settle_spend(record, workspace_id=None):
        recorded.append(record)
        return SimpleNamespace(pk="entry-marker-1"), True

    monkeypatch.setattr(managed_credits, "settle_spend", _fake_settle_spend)

    res = tool_credit_settlement.settle_managed_tool_call(
        org,
        event_id="evt-scoped-1",
        app_id="exa",
        tool_name="search",
        credential_type="managed",
        succeeded=True,
    )
    assert res.charge_state == "settled_scoped"
    assert res.scoped_applied_micros == 5000
    assert res.wallet_debited_micros == 0
    assert res.wallet_entry_id == "entry-marker-1"
    assert len(recorded) == 1
    assert recorded[0]["billed_micros"] == 0
    assert recorded[0]["charge_state"] == "settled_scoped"


def test_admin_contract_and_invoice_status_are_readonly_and_gated():
    contract_admin = OrganizationBillingContractAdmin(
        OrganizationBillingContract, admin.site
    )
    invoice_admin = CustomContractInvoiceAdmin(CustomContractInvoice, admin.site)
    invoice_inline = CustomContractInvoiceInline(
        OrganizationBillingContract, admin.site
    )
    assert "status" in contract_admin.readonly_fields
    assert "status" in invoice_admin.readonly_fields
    assert "status" in invoice_inline.readonly_fields

    staff_user = SimpleNamespace(
        pk=1,
        is_authenticated=True,
        is_active=True,
        is_superuser=False,
        has_perm=lambda _p: False,
    )
    req = SimpleNamespace(user=staff_user)
    new_contract = SimpleNamespace(
        pk=None,
        status=ContractStatusChoices.ACTIVE,
        updated_by=None,
        save=MagicMock(),
    )
    with patch.object(
        contract_admin, "_has_finance_action_permission", return_value=False
    ):
        contract_admin.save_model(req, new_contract, form=None, change=False)
    assert new_contract.status == ContractStatusChoices.PENDING_PAYMENT
    assert new_contract.save.called

    new_invoice = SimpleNamespace(
        pk=None,
        contract_id=None,
        organization_id=1,
        recorded_by_id=None,
        status=ContractInvoiceStatusChoices.PAID,
        save=MagicMock(),
    )
    with patch.object(
        invoice_admin, "_has_finance_action_permission", return_value=False
    ):
        invoice_admin.save_model(req, new_invoice, form=None, change=False)
    assert new_invoice.status == ContractInvoiceStatusChoices.DRAFT
    assert new_invoice.save.called


def test_grant_admin_save_model_updates_only_changed_fields_without_overwriting_balance(
    monkeypatch,
):
    grant_admin = ScopedCreditGrantAdmin(ScopedCreditGrant, admin.site)
    locked_row = SimpleNamespace(
        pk=42,
        name="Old Name",
        active=True,
        remaining_balance_usd=Decimal("750.123456"),
        save=MagicMock(),
    )
    mock_mgr = MagicMock()
    mock_mgr.select_for_update.return_value.get.return_value = locked_row
    monkeypatch.setattr(ScopedCreditGrant, "objects", mock_mgr)
    monkeypatch.setattr("django.db.transaction.atomic", lambda: nullcontext())

    stale_obj = SimpleNamespace(
        pk=42,
        created_by_id=1,
        name="Renamed Grant",
        remaining_balance_usd=Decimal("1000.000000"),
    )
    form = SimpleNamespace(changed_data=["name", "remaining_balance_usd"])
    req = SimpleNamespace(user=SimpleNamespace(pk=1, is_authenticated=True))
    grant_admin.save_model(req, stale_obj, form, change=True)

    assert locked_row.name == "Renamed Grant"
    assert locked_row.remaining_balance_usd == Decimal("750.123456")
    assert stale_obj.remaining_balance_usd == Decimal("750.123456")
    locked_row.save.assert_called_once_with(update_fields=["name", "updated_at"])


def test_refill_monthly_rollover_preserves_six_decimal_micro_precision(monkeypatch):
    now = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
    locked = SimpleNamespace(
        id=7,
        pk=7,
        organization=SimpleNamespace(pk="org-1"),
        active=True,
        expires_at=None,
        total_months=12,
        months_granted=1,
        rollover_unused=True,
        monthly_amount_usd=Decimal("100.000000"),
        remaining_balance_usd=Decimal("10.123456"),
        last_refilled_at=None,
        next_refill_at=None,
        save=MagicMock(),
    )
    mock_grant_mgr = MagicMock()
    mock_grant_mgr.filter.return_value.values_list.return_value.first.return_value = (
        None
    )
    mock_grant_mgr.select_for_update.return_value.get.return_value = locked
    monkeypatch.setattr(scoped_credits.ScopedCreditGrant, "objects", mock_grant_mgr)

    created_entries: list[dict] = []
    mock_ledger_mgr = MagicMock()
    mock_ledger_mgr.filter.return_value.exists.return_value = False
    mock_ledger_mgr.create.side_effect = lambda **kw: created_entries.append(kw)
    monkeypatch.setattr(
        scoped_credits.ScopedCreditLedgerEntry, "objects", mock_ledger_mgr
    )
    monkeypatch.setattr(scoped_credits.transaction, "atomic", lambda: nullcontext())

    res = scoped_credits.refill_monthly_scoped_credits(locked, now=now)
    assert res["refilled"] is True
    assert res["balance_after_usd"] == Decimal("110.123456")
    assert locked.remaining_balance_usd == Decimal("110.123456")
    assert created_entries[0]["balance_after_usd"] == Decimal("110.123456")


def test_custom_contract_invoice_rejects_org_mismatch():
    inv = CustomContractInvoice(invoice_number="INV-1", amount_usd=Decimal("500.00"))
    inv.contract_id = 10
    inv.organization_id = "org-b"
    with patch.object(
        CustomContractInvoice,
        "contract",
        new_callable=lambda: property(
            lambda _self: SimpleNamespace(organization_id="org-a")
        ),
    ):
        with pytest.raises(ValidationError):
            inv.clean()


def test_retention_plan_resolution_falls_back_to_subscription_when_no_contract(
    monkeypatch,
):
    contract_qs = MagicMock()
    contract_qs.filter.return_value = contract_qs
    contract_qs.order_by.return_value = contract_qs
    contract_qs.only.return_value = contract_qs
    contract_qs.first.return_value = None
    monkeypatch.setattr(OrganizationBillingContract, "objects", contract_qs)

    sub_qs = MagicMock()
    sub_qs.filter.return_value.first.return_value = SimpleNamespace(
        plan="business", plan_v2="business"
    )
    from ee.usage.models.usage import OrganizationSubscription

    monkeypatch.setattr(OrganizationSubscription, "objects", sub_qs)

    cfg = retention_policy.resolve_org_plan_config(SimpleNamespace(pk="org-biz"))
    assert cfg.plan_key == "business"
    assert cfg.included_days == 90


def test_self_hosted_retention_shortening_refused_without_deletion_worker(monkeypatch):
    org = SimpleNamespace(pk="org-sh", id="org-sh", name="SelfHosted")
    row = SimpleNamespace(
        organization=org,
        organization_id="org-sh",
        data_type=RetentionDataTypeChoices.TRACES,
        retention_days=365,
        days_saved_at=datetime(2026, 12, 1, tzinfo=UTC),
        gateway_log_storage_mode="raw_050",
        pending_days=None,
        pending_effective_at=None,
        custom_enterprise_override=False,
        deleted=False,
        save=MagicMock(),
    )
    monkeypatch.setattr(
        retention_policy,
        "resolve_org_plan_config",
        lambda _o: retention_policy.PLAN_RETENTION_CONFIGS["business"],
    )
    monkeypatch.setattr(
        retention_policy, "_load_org_policies", lambda _o: {row.data_type: row}
    )
    monkeypatch.setattr(
        retention_policy, "_get_org_hard_spend_cap_usd", lambda _o: None
    )
    monkeypatch.setattr(
        retention_policy, "_retention_deletion_worker_available", lambda: False
    )
    monkeypatch.setattr(retention_policy.transaction, "atomic", lambda: nullcontext())
    mock_mgr = MagicMock()
    mock_mgr.select_for_update.return_value.filter.return_value = [row]
    monkeypatch.setattr(OrganizationRetentionPolicy, "objects", mock_mgr)

    preview = retention_policy.preview_retention_change(
        org,
        {"data_type": "traces", "days": 90},
        stored_gb_map={"traces": 10},
        self_hosted=True,
    )
    assert preview["enforcement_available"] is False
    assert preview["deletes_on"] is None
    assert preview["retention"]["deletes_on"] is None

    with pytest.raises(retention_policy.RetentionPolicyError) as exc_info:
        retention_policy.apply_retention_change(
            org,
            {"data_type": "traces", "days": 90, "confirm_shortening": True},
            stored_gb_map={"traces": 10},
            self_hosted=True,
        )
    assert exc_info.value.code == "retention_enforcement_unavailable"
    assert exc_info.value.status_code == 409


def test_retention_confirm_shortening_and_post_grace_effective_window(monkeypatch):
    assert retention_policy._is_shortening_confirmed({"confirm_shortening": True}, [90])

    org = SimpleNamespace(pk="org-grace", id="org-grace", name="Grace")
    past_grace = datetime(2026, 12, 10, 0, 0, tzinfo=UTC)
    after_grace = past_grace + timedelta(hours=1)
    row = SimpleNamespace(
        organization=org,
        organization_id="org-grace",
        data_type=RetentionDataTypeChoices.TRACES,
        retention_days=365,
        days_saved_at=datetime(2026, 12, 1, tzinfo=UTC),
        gateway_log_storage_mode="raw_050",
        pending_days=90,
        pending_effective_at=past_grace,
        custom_enterprise_override=False,
        deleted=False,
    )
    monkeypatch.setattr(
        retention_policy,
        "resolve_org_plan_config",
        lambda _o: retention_policy.PLAN_RETENTION_CONFIGS["business"],
    )
    monkeypatch.setattr(
        retention_policy, "_load_org_policies", lambda _o: {row.data_type: row}
    )
    monkeypatch.setattr(
        retention_policy, "_get_org_hard_spend_cap_usd", lambda _o: None
    )

    summary = retention_policy.get_org_retention_summary(
        org, stored_gb_map={"traces": 10}, now=after_grace
    )
    assert summary["retention_days"]["traces"] == 90
    assert summary["policies"]["traces"]["pending_change"] is None

    preview = retention_policy.preview_retention_change(
        org,
        {"data_type": "traces", "days": 90},
        stored_gb_map={"traces": 10},
        now=after_grace,
    )
    assert preview["is_shortening"] is False
    assert preview["retention"]["current_days"] == 90
