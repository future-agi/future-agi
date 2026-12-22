"""Comprehensive tests for Flexible Enterprise / Custom Billing Contracts,
Direct Mercury Bank Transfer Invoicing, Startup Plan & Category-Scoped Monthly
Credits, Django Admin Console (forms & actions), and GET /ee/usage/custom-billing/.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from django.contrib import admin
from django.contrib.messages.storage.fallback import FallbackStorage
from django.core.exceptions import ValidationError
from django.test import RequestFactory
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization import Organization
from accounts.models.user import User
from ee.usage.admin import (
    CustomContractInvoiceAdmin,
    OrganizationBillingContractAdmin,
    OrganizationSubscriptionAdmin,
    ScopedCreditGrantAdmin,
    ScopedCreditGrantAdminForm,
)
from ee.usage.models.custom_billing import (
    ContractBillingCadenceChoices,
    ContractInvoicePaymentRailChoices,
    ContractInvoiceStatusChoices,
    ContractPaymentRailChoices,
    ContractPlanKeyChoices,
    ContractStatusChoices,
    CustomContractInvoice,
    OrganizationBillingContract,
    ScopedCreditGrant,
    ScopedCreditLedgerEntry,
)
from ee.usage.models.usage import (
    BillingIntervalChoices,
    BillingMethodChoices,
    OrganizationSubscription,
    PlanChoices,
    SubscriptionTier,
    SubscriptionTierChoices,
)
from ee.usage.services.scoped_credits import (
    apply_startup_plan_preset,
    consume_scoped_credits,
    get_org_custom_billing_summary,
    mark_contract_invoice_paid,
    refill_monthly_scoped_credits,
)
from ee.usage.views.custom_billing import CustomBillingSummaryView

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _enable_cloud_netting_for_startup_tests(request, monkeypatch):
    if (
        request.cls is not None
        and request.cls.__name__ == "TestSelfHostedScopedCreditsHidden"
    ):
        return
    monkeypatch.setattr(
        "ee.usage.services.scoped_credits.scoped_credit_netting_available",
        lambda: True,
    )


def _make_org(name: str = "Acme AI"):
    return Organization.objects.create(name=name)


def _make_user(
    email: str = "ops@futureagi.com",
    *,
    is_staff: bool = True,
    is_superuser: bool = True,
):
    kwargs = {"email": email, "is_staff": is_staff, "is_superuser": is_superuser}
    field_names = {f.name for f in User._meta.get_fields()}
    if "username" in field_names:
        kwargs["username"] = email.split("@")[0] + "_" + str(abs(hash(email)) % 10000)
    return User.objects.create(**kwargs)


def _make_admin_request(user):
    rf = RequestFactory()
    req = rf.post("/admin/")
    req.user = user
    req.session = {}
    req._messages = FallbackStorage(req)
    return req


# ── 1. Custom Enterprise Contracts (1 / 3 / 6 / 12 / custom months) ─────────


class TestCustomBillingContracts:
    @pytest.mark.parametrize(
        "cadence,expected_months",
        [
            (ContractBillingCadenceChoices.MONTHLY, 1),
            (ContractBillingCadenceChoices.QUARTERLY, 3),
            (ContractBillingCadenceChoices.SEMI_ANNUAL, 6),
            (ContractBillingCadenceChoices.ANNUAL, 12),
        ],
    )
    def test_standard_cadences_auto_sync_cycle_months(self, cadence, expected_months):
        org = _make_org(f"Enterprise-{cadence}")
        contract = OrganizationBillingContract.objects.create(
            organization=org,
            plan_key=ContractPlanKeyChoices.ENTERPRISE,
            plan_display_name="Enterprise Custom",
            status=ContractStatusChoices.ACTIVE,
            billing_cadence=cadence,
            billing_cycle_months=99,  # overridden by save()
            contract_price_usd=Decimal("15000.00"),
            payment_rail=ContractPaymentRailChoices.MERCURY_BANK_TRANSFER,
            mercury_account_note="Mercury Operating — Enterprise Wire",
            wire_instructions="ACH/Wire to Mercury account ref INV-ENT",
            sandbox_concurrency_limit=120,
            max_gpus_limit=16,
            observe_retention_days=365,
            memory_gb_included=Decimal("500.00"),
            mcp_calls_included=1_000_000,
            workspaces_limit=50,
            hard_spend_cap_usd=Decimal("50000.00"),
            extra_limits={"custom_sla_hours": 1},
            internal_notes="CONFIDENTIAL: 25% founder discount approved",
        )
        assert contract.billing_cycle_months == expected_months
        limits = contract.effective_custom_limits()
        assert limits["sandbox_concurrency_limit"] == 120
        assert limits["max_gpus_limit"] == 16
        assert limits["observe_retention_days"] == 365
        assert limits["memory_gb_included"] == 500.0
        assert limits["mcp_calls_included"] == 1_000_000
        assert limits["workspaces_limit"] == 50
        assert limits["hard_spend_cap_usd"] == 50000.0
        assert limits["custom_sla_hours"] == 1

    def test_custom_months_cadence_preserves_custom_length(self):
        org = _make_org("Custom4Mo")
        contract = OrganizationBillingContract.objects.create(
            organization=org,
            plan_key=ContractPlanKeyChoices.CUSTOM,
            plan_display_name="Design Partner (4-Mo Pilot)",
            billing_cadence=ContractBillingCadenceChoices.CUSTOM_MONTHS,
            billing_cycle_months=4,
            contract_price_usd=Decimal("8000.00"),
            payment_rail=ContractPaymentRailChoices.STRIPE_INVOICE,
        )
        contract.full_clean()
        assert contract.billing_cycle_months == 4

    def test_end_date_before_start_date_fails_validation(self):
        org = _make_org("BadDates")
        contract = OrganizationBillingContract(
            organization=org,
            plan_key=ContractPlanKeyChoices.ENTERPRISE,
            plan_display_name="Enterprise",
            contract_start_date=date(2026, 6, 1),
            contract_end_date=date(2026, 5, 1),
        )
        with pytest.raises(ValidationError):
            contract.full_clean()

    def test_usage_enums_extended_backwards_compatibly(self):
        assert PlanChoices.STARTUP == "startup"
        assert BillingIntervalChoices.QUARTERLY == "quarterly"
        assert BillingIntervalChoices.SEMI_ANNUAL == "semi_annual"
        assert BillingIntervalChoices.CUSTOM == "custom"
        assert BillingMethodChoices.MERCURY_BANK_TRANSFER == "mercury_bank_transfer"


# ── 2. Stripe Invoice & Direct Mercury Bank Transfer Activation ─────────────


class TestContractInvoicingAndMercuryBankTransfer:
    def test_stripe_invoice_and_mercury_bank_transfer_paid_flow(self):
        org = _make_org("MercuryCorp")
        ops_user = _make_user("finance@futureagi.com")
        now = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)

        contract = OrganizationBillingContract.objects.create(
            organization=org,
            plan_key=ContractPlanKeyChoices.ENTERPRISE,
            plan_display_name="Enterprise Quarterly",
            status=ContractStatusChoices.PENDING_PAYMENT,
            billing_cadence=ContractBillingCadenceChoices.QUARTERLY,
            contract_price_usd=Decimal("24000.00"),
            payment_rail=ContractPaymentRailChoices.MERCURY_BANK_TRANSFER,
            wire_instructions="Wire to Mercury · Memo: ENT-Q1-2026",
        )
        grant = ScopedCreditGrant.objects.create(
            organization=org,
            contract=contract,
            name="Enterprise Eval Credits",
            eligible_categories=["observe", "evaluate"],
            monthly_amount_usd=Decimal("2500.00"),
            remaining_balance_usd=Decimal("0.00"),
            total_months=12,
            active=True,
        )

        # Also create a Stripe invoice record on the same contract
        stripe_inv = CustomContractInvoice.objects.create(
            contract=contract,
            organization=org,
            invoice_number="INV-STR-2026-001",
            po_number="PO-9910",
            amount_usd=Decimal("24000.00"),
            billing_cadence=ContractBillingCadenceChoices.QUARTERLY,
            payment_rail=ContractInvoicePaymentRailChoices.STRIPE_INVOICE,
            stripe_invoice_id="in_test_12345",
            status=ContractInvoiceStatusChoices.SENT,
        )
        assert stripe_inv.payment_rail == "stripe_invoice"

        # Create Mercury Bank Transfer invoice
        mercury_inv = CustomContractInvoice.objects.create(
            contract=contract,
            organization=org,
            invoice_number="INV-MRC-2026-002",
            po_number="PO-9911",
            amount_usd=Decimal("24000.00"),
            billing_cadence=ContractBillingCadenceChoices.QUARTERLY,
            payment_rail=ContractInvoicePaymentRailChoices.MERCURY_BANK_TRANSFER,
            status=ContractInvoiceStatusChoices.PENDING_TRANSFER,
        )

        # Atomically mark Mercury transfer paid -> activates contract & triggers due credit refill!
        res = mark_contract_invoice_paid(
            mercury_inv,
            mercury_reference="MRC-ACH-20261209-8841",
            actor=ops_user,
            now=now,
        )

        mercury_inv.refresh_from_db()
        contract.refresh_from_db()
        grant.refresh_from_db()

        assert mercury_inv.status == ContractInvoiceStatusChoices.PAID
        assert mercury_inv.paid_at == now
        assert mercury_inv.recorded_by == ops_user
        assert mercury_inv.mercury_transfer_reference == "MRC-ACH-20261209-8841"
        assert contract.status == ContractStatusChoices.ACTIVE
        assert grant.remaining_balance_usd == Decimal("2500.00")
        assert grant.months_granted == 1
        assert len(res["refills"]) == 1
        assert res["refills"][0]["refilled"] is True


# ── 3 & 4. Startup Plan Preset + Scoped Credit Consumption ──────────────────


class TestStartupPlanAndScopedCredits:
    def test_startup_preset_and_category_scoped_consumption(self):
        org = _make_org("StartupSeedCo")
        ops_user = _make_user("founder@futureagi.com")
        now = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)

        res = apply_startup_plan_preset(org, actor=ops_user, now=now)
        contract = res["contract"]
        grant = res["grant"]

        assert contract.plan_key == ContractPlanKeyChoices.STARTUP
        assert contract.plan_display_name == "Startup Plan"
        assert contract.contract_price_usd == Decimal("0.00")
        assert contract.payment_rail == ContractPaymentRailChoices.COMPED
        assert contract.allow_self_serve_addons is True
        assert contract.allow_plan_change is True

        assert grant.eligible_categories == ["observe", "evaluate"]
        assert grant.monthly_amount_usd == Decimal("1000.00")
        assert grant.remaining_balance_usd == Decimal("1000.00")
        assert grant.months_granted == 1
        assert grant.total_months == 12

        # 1. $250 Observe -> fully covered
        r_obs = consume_scoped_credits(
            org, "observe", Decimal("250.00"), idempotency_key="chg-obs-1", now=now
        )
        assert r_obs["applied_usd"] == Decimal("250.00")
        assert r_obs["remainder_to_bill_usd"] == Decimal("0.00")
        assert r_obs["idempotent_replay"] is False

        # 2. $150 Evaluate -> fully covered (leaving $600.00)
        r_eval = consume_scoped_credits(
            org, "evaluate", Decimal("150.00"), idempotency_key="chg-eval-1", now=now
        )
        assert r_eval["applied_usd"] == Decimal("150.00")
        assert r_eval["remainder_to_bill_usd"] == Decimal("0.00")

        grant.refresh_from_db()
        assert grant.remaining_balance_usd == Decimal("600.00")

        # 3. $80 Sandboxes -> NOT eligible -> $0 applied, full $80 billed normally (NEVER blocked!)
        r_sbx = consume_scoped_credits(
            org, "sandboxes", Decimal("80.00"), idempotency_key="chg-sbx-1", now=now
        )
        assert r_sbx["applied_usd"] == Decimal("0.00")
        assert r_sbx["remainder_to_bill_usd"] == Decimal("80.00")
        assert r_sbx["grants_used"] == []

        # 4. $100 Deployments / Add-on -> NOT eligible -> $0 applied, full $100 billed normally
        r_dep = consume_scoped_credits(
            org, "deployments", Decimal("100.00"), idempotency_key="chg-dep-1", now=now
        )
        assert r_dep["applied_usd"] == Decimal("0.00")
        assert r_dep["remainder_to_bill_usd"] == Decimal("100.00")

        # Balance untouched by non-eligible categories
        grant.refresh_from_db()
        assert grant.remaining_balance_usd == Decimal("600.00")

        # 5. Partial coverage: $750 Observe draws $600, remainder $150 billed normally
        r_partial = consume_scoped_credits(
            org,
            "observe",
            Decimal("750.00"),
            idempotency_key="chg-obs-partial",
            now=now,
        )
        assert r_partial["applied_usd"] == Decimal("600.00")
        assert r_partial["remainder_to_bill_usd"] == Decimal("150.00")
        grant.refresh_from_db()
        assert grant.remaining_balance_usd == Decimal("0.00")

    def test_idempotency_never_double_deducts(self):
        org = _make_org("IdemCo")
        now = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
        res = apply_startup_plan_preset(org, now=now)
        grant = res["grant"]

        first = consume_scoped_credits(
            org, "observe", Decimal("120.00"), idempotency_key="evt-unique-42", now=now
        )
        second = consume_scoped_credits(
            org, "observe", Decimal("120.00"), idempotency_key="evt-unique-42", now=now
        )
        assert first["applied_usd"] == Decimal("120.00")
        assert second["applied_usd"] == Decimal("120.00")
        assert second["remainder_to_bill_usd"] == Decimal("0.00")
        assert second["idempotent_replay"] is True

        grant.refresh_from_db()
        assert grant.remaining_balance_usd == Decimal("880.00")

    def test_refill_rollover_false_vs_true_and_total_months_and_expiry(self):
        org = _make_org("RefillCo")
        m1 = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
        m2 = datetime(2026, 2, 1, 0, 0, tzinfo=UTC)
        m3 = datetime(2026, 3, 1, 0, 0, tzinfo=UTC)

        # Grant A: rollover_unused=False, total_months=2
        g_reset = ScopedCreditGrant.objects.create(
            organization=org,
            name="Reset Grant",
            eligible_categories=["observe"],
            monthly_amount_usd=Decimal("1000.00"),
            remaining_balance_usd=Decimal("0.00"),
            rollover_unused=False,
            total_months=2,
            active=True,
        )
        r1 = refill_monthly_scoped_credits(g_reset, now=m1)
        assert r1["refilled"] is True
        assert g_reset.remaining_balance_usd == Decimal("1000.00")

        # Same month refill is idempotent
        r1_dup = refill_monthly_scoped_credits(g_reset, now=m1)
        assert r1_dup["refilled"] is False
        assert r1_dup["reason"] == "already_refilled_for_month"

        # Spend $400 -> $600 remaining
        consume_scoped_credits(
            org, "observe", Decimal("400.00"), idempotency_key="spend-m1", now=m1
        )
        g_reset.refresh_from_db()
        assert g_reset.remaining_balance_usd == Decimal("600.00")

        # Month 2 refill with rollover_unused=False resets to $1,000.00
        r2 = refill_monthly_scoped_credits(g_reset, now=m2)
        assert r2["refilled"] is True
        assert g_reset.remaining_balance_usd == Decimal("1000.00")
        assert g_reset.months_granted == 2

        # Month 3 blocked by total_months=2
        r3 = refill_monthly_scoped_credits(g_reset, now=m3)
        assert r3["refilled"] is False
        assert r3["reason"] == "total_months_reached"

        # Grant B: rollover_unused=True + expires_at enforcement
        g_roll = ScopedCreditGrant.objects.create(
            organization=org,
            name="Rollover Grant",
            eligible_categories=["evaluate"],
            monthly_amount_usd=Decimal("500.00"),
            remaining_balance_usd=Decimal("200.00"),
            rollover_unused=True,
            expires_at=m3,
            active=True,
        )
        rr1 = refill_monthly_scoped_credits(g_roll, now=m1)
        assert rr1["refilled"] is True
        assert g_roll.remaining_balance_usd == Decimal("700.00")

        # At/after expires_at -> refused
        rr_exp = refill_monthly_scoped_credits(g_roll, now=m3)
        assert rr_exp["refilled"] is False
        assert rr_exp["reason"] == "expired"

    def test_ledger_entry_is_immutable(self):
        org = _make_org("LedgerImmut")
        now = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
        apply_startup_plan_preset(org, now=now)
        entry = ScopedCreditLedgerEntry.objects.filter(organization=org).first()
        assert entry is not None

        entry.amount_usd = Decimal("9999.0000")
        with pytest.raises(ValueError, match="immutable"):
            entry.save()

        with pytest.raises(ValueError, match="immutable"):
            entry.delete()


# ── 5. Customer API Summary & Internal Notes Privacy ────────────────────────


class TestCustomerBillingSummaryAPI:
    def test_summary_and_api_view_never_leak_internal_notes(self, monkeypatch):
        # Cloud path: scoped credits are netted by the Cloud invoice/overview path.
        monkeypatch.setattr(
            "ee.usage.services.scoped_credits.scoped_credit_netting_available",
            lambda: True,
        )
        org = _make_org("SecretNotesOrg")
        user = _make_user("member@secret.ai", is_staff=False, is_superuser=False)
        user.organization = org
        now = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)

        res = apply_startup_plan_preset(org, now=now)
        contract = res["contract"]
        contract.internal_notes = "TOP_SECRET_SALES_DISCOUNT_DO_NOT_SHARE"
        contract.save(update_fields=["internal_notes", "updated_at"])

        summary = get_org_custom_billing_summary(org, now=now)
        assert summary["custom_contract"]["plan_key"] == "startup"
        assert summary["custom_contract"]["plan_display_name"] == "Startup Plan"
        assert summary["custom_contract"]["allow_self_serve_addons"] is True
        assert summary["custom_contract"]["allow_plan_change"] is True
        assert "internal_notes" not in summary["custom_contract"]
        assert "TOP_SECRET_SALES_DISCOUNT_DO_NOT_SHARE" not in str(summary)
        assert summary["scoped_credits"]["total_remaining_usd"] == 1000.0
        assert summary["scoped_credits"]["grants"][0]["eligible_categories"] == [
            "observe",
            "evaluate",
        ]

        # Test DRF APIView directly
        arf = APIRequestFactory()
        request = arf.get("/usage/custom-billing/")
        force_authenticate(request, user=user)
        response = CustomBillingSummaryView.as_view()(request)
        assert response.status_code == 200
        assert response.data["custom_contract"]["plan_display_name"] == "Startup Plan"
        assert "internal_notes" not in response.data["custom_contract"]
        assert "TOP_SECRET_SALES_DISCOUNT_DO_NOT_SHARE" not in str(response.data)


# ── 6. Django Admin Forms & One-Click Actions ───────────────────────────────


class TestDjangoAdminConsole:
    def test_scoped_credit_admin_form_uses_multi_checkbox_and_validates(self):
        org = _make_org("AdminFormOrg")
        form = ScopedCreditGrantAdminForm(
            data={
                "organization": org.pk,
                "name": "Custom Admin Grant",
                "eligible_categories": ["observe", "evaluate", "memory"],
                "monthly_amount_usd": "1000.00",
                "remaining_balance_usd": "1000.00",
                "months_granted": 0,
                "active": True,
            }
        )
        assert form.is_valid(), form.errors
        assert form.cleaned_data["eligible_categories"] == [
            "observe",
            "evaluate",
            "memory",
        ]

        bad_form = ScopedCreditGrantAdminForm(
            data={
                "organization": org.pk,
                "name": "Invalid Scope Grant",
                "eligible_categories": ["not_a_real_scope"],
                "monthly_amount_usd": "100.00",
                "remaining_balance_usd": "100.00",
                "months_granted": 0,
                "active": True,
            }
        )
        assert not bad_form.is_valid()
        assert "eligible_categories" in bad_form.errors

    def test_admin_actions_execute_cleanly(self):
        org = _make_org("AdminActionsOrg")
        staff = _make_user("admin@futureagi.com")
        req = _make_admin_request(staff)

        contract = OrganizationBillingContract.objects.create(
            organization=org,
            plan_key=ContractPlanKeyChoices.CUSTOM,
            plan_display_name="Pending Enterprise",
            status=ContractStatusChoices.PENDING_PAYMENT,
            billing_cadence=ContractBillingCadenceChoices.SEMI_ANNUAL,
            contract_price_usd=Decimal("30000.00"),
            payment_rail=ContractPaymentRailChoices.MERCURY_BANK_TRANSFER,
        )
        contract_admin = OrganizationBillingContractAdmin(
            OrganizationBillingContract, admin.site
        )

        # Pause & Activate actions
        contract_admin.action_pause_contracts(
            req, OrganizationBillingContract.objects.filter(pk=contract.pk)
        )
        contract.refresh_from_db()
        assert contract.status == ContractStatusChoices.PAUSED

        contract_admin.action_activate_contracts(
            req, OrganizationBillingContract.objects.filter(pk=contract.pk)
        )
        contract.refresh_from_db()
        assert contract.status == ContractStatusChoices.ACTIVE

        # Apply Startup Preset action
        contract_admin.action_apply_startup_preset(
            req, OrganizationBillingContract.objects.filter(pk=contract.pk)
        )
        contract.refresh_from_db()
        assert contract.plan_key == ContractPlanKeyChoices.STARTUP
        assert contract.plan_display_name == "Startup Plan"
        assert contract_admin.active_scoped_credits_usd(contract) == "$1,000.00"

        # Invoice Mark Paid & Activate action
        contract.status = ContractStatusChoices.PENDING_PAYMENT
        contract.save(update_fields=["status"])
        inv = CustomContractInvoice.objects.create(
            contract=contract,
            organization=org,
            invoice_number="INV-ADMIN-001",
            amount_usd=Decimal("12000.00"),
            payment_rail=ContractInvoicePaymentRailChoices.MERCURY_BANK_TRANSFER,
            status=ContractInvoiceStatusChoices.PENDING_TRANSFER,
        )
        inv_admin = CustomContractInvoiceAdmin(CustomContractInvoice, admin.site)
        inv_admin.action_mark_paid_and_activate(
            req, CustomContractInvoice.objects.filter(pk=inv.pk)
        )
        inv.refresh_from_db()
        contract.refresh_from_db()
        assert inv.status == ContractInvoiceStatusChoices.PAID
        assert contract.status == ContractStatusChoices.ACTIVE

        # ScopedCreditGrantAdmin refill action
        grant = ScopedCreditGrant.objects.create(
            organization=org,
            contract=contract,
            name="Admin Refill Grant",
            eligible_categories=["observe"],
            monthly_amount_usd=Decimal("500.00"),
            remaining_balance_usd=Decimal("0.00"),
            active=True,
        )
        grant_admin = ScopedCreditGrantAdmin(ScopedCreditGrant, admin.site)
        grant_admin.action_refill_monthly_credits(
            req, ScopedCreditGrant.objects.filter(pk=grant.pk)
        )
        grant.refresh_from_db()
        assert grant.remaining_balance_usd == Decimal("500.00")

        # OrganizationSubscriptionAdmin Grant Startup Plan action
        org2 = _make_org("SubActionOrg")
        tier = SubscriptionTier.objects.create(
            name=SubscriptionTierChoices.FREE, description="Free"
        )
        sub = OrganizationSubscription.objects.create(
            organization=org2, subscription_tier=tier, plan=PlanChoices.FREE
        )
        sub_admin = OrganizationSubscriptionAdmin(OrganizationSubscription, admin.site)
        sub_admin.action_grant_startup_plan(
            req, OrganizationSubscription.objects.filter(pk=sub.pk)
        )
        assert OrganizationBillingContract.objects.filter(
            organization=org2, plan_key=ContractPlanKeyChoices.STARTUP
        ).exists()
        assert ScopedCreditGrant.objects.filter(
            organization=org2, remaining_balance_usd=Decimal("1000.00")
        ).exists()


class TestSelfHostedScopedCreditsHidden:
    def test_startup_grants_hidden_without_cloud_invoice_path(self, monkeypatch):
        monkeypatch.setattr(
            "ee.usage.services.scoped_credits.scoped_credit_netting_available",
            lambda: False,
        )
        org = _make_org("SelfHostedStartup")
        now = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
        apply_startup_plan_preset(org, now=now)

        summary = get_org_custom_billing_summary(org, now=now)

        assert summary["scoped_credits"]["grants"] == []
        assert summary["scoped_credits"]["total_remaining_usd"] == 0.0
        assert summary["scoped_credits"]["total_monthly_usd"] == 0.0
        assert summary["scoped_credits"]["netting_available"] is False

    def test_netting_available_follows_cloud_control_plane_install(self, monkeypatch):
        from ee.usage.services import scoped_credits as svc

        monkeypatch.setattr(svc.apps, "is_installed", lambda name: True)
        assert svc.scoped_credit_netting_available() is True
        monkeypatch.setattr(svc.apps, "is_installed", lambda name: False)
        assert svc.scoped_credit_netting_available() is False


class TestContractStatusAndWindowRefillGuards:
    @pytest.mark.parametrize(
        "status",
        [
            ContractStatusChoices.PENDING_PAYMENT,
            ContractStatusChoices.PAUSED,
            ContractStatusChoices.EXPIRED,
            ContractStatusChoices.CANCELED,
        ],
    )
    def test_refill_skips_non_active_contract(self, status):
        from ee.usage.services.scoped_credits import refill_due_monthly_scoped_credits

        org = _make_org(f"Inactive-{status}")
        now = datetime(2026, 4, 15, 12, 0, tzinfo=UTC)
        contract = OrganizationBillingContract.objects.create(
            organization=org,
            plan_key=ContractPlanKeyChoices.CUSTOM,
            plan_display_name="Custom Plan",
            status=status,
        )
        grant = ScopedCreditGrant.objects.create(
            organization=org,
            contract=contract,
            name="Contract Grant",
            eligible_categories=["observe"],
            monthly_amount_usd=Decimal("500.00"),
            remaining_balance_usd=Decimal("0.00"),
            active=True,
        )

        direct = refill_monthly_scoped_credits(grant, now=now)
        assert direct["refilled"] is False
        assert direct["reason"] == "contract_inactive"
        grant.refresh_from_db()
        assert grant.remaining_balance_usd == Decimal("0.00")

        batch = refill_due_monthly_scoped_credits(now=now)
        assert not any(
            r.get("grant_id") == grant.id and r.get("refilled")
            for r in batch["results"]
        )

    def test_refill_skips_deleted_and_out_of_window_contracts_and_keeps_independent_grants(
        self,
    ):
        from datetime import date

        from ee.usage.services.scoped_credits import refill_due_monthly_scoped_credits

        org = _make_org("WindowCo")
        org_other = _make_org("OtherWindowCo")
        now = datetime(2026, 5, 10, 12, 0, tzinfo=UTC)

        # Future contract window -> contract_out_of_window
        c_future = OrganizationBillingContract.objects.create(
            organization=org,
            plan_key=ContractPlanKeyChoices.ENTERPRISE,
            plan_display_name="Future Enterprise",
            status=ContractStatusChoices.ACTIVE,
            contract_start_date=date(2026, 6, 1),
            contract_end_date=date(2027, 5, 31),
        )
        g_future = ScopedCreditGrant.objects.create(
            organization=org,
            contract=c_future,
            name="Future Contract Grant",
            eligible_categories=["observe"],
            monthly_amount_usd=Decimal("300.00"),
            remaining_balance_usd=Decimal("0.00"),
            active=True,
        )
        res_future = refill_monthly_scoped_credits(g_future, now=now)
        assert res_future["refilled"] is False
        assert res_future["reason"] == "contract_out_of_window"

        # Ended contract -> contract_out_of_window
        c_ended = OrganizationBillingContract.objects.create(
            organization=org_other,
            plan_key=ContractPlanKeyChoices.ENTERPRISE,
            plan_display_name="Ended Enterprise",
            status=ContractStatusChoices.ACTIVE,
            contract_start_date=date(2025, 1, 1),
            contract_end_date=date(2026, 5, 1),
        )
        g_ended = ScopedCreditGrant.objects.create(
            organization=org_other,
            contract=c_ended,
            name="Ended Contract Grant",
            eligible_categories=["observe"],
            monthly_amount_usd=Decimal("400.00"),
            remaining_balance_usd=Decimal("0.00"),
            active=True,
        )
        res_ended = refill_monthly_scoped_credits(g_ended, now=now)
        assert res_ended["refilled"] is False
        assert res_ended["reason"] == "contract_out_of_window"

        # Independent grant (contract=None) must still refill cleanly in batch.
        g_indep = ScopedCreditGrant.objects.create(
            organization=org,
            contract=None,
            name="Independent Grant",
            eligible_categories=["observe"],
            monthly_amount_usd=Decimal("250.00"),
            remaining_balance_usd=Decimal("0.00"),
            active=True,
        )
        batch = refill_due_monthly_scoped_credits(now=now)
        g_indep.refresh_from_db()
        g_future.refresh_from_db()
        g_ended.refresh_from_db()
        assert g_indep.remaining_balance_usd == Decimal("250.00")
        assert g_future.remaining_balance_usd == Decimal("0.00")
        assert g_ended.remaining_balance_usd == Decimal("0.00")
        assert any(
            r.get("grant_id") == g_indep.id and r.get("refilled")
            for r in batch["results"]
        )

        # Soft-deleted active contract -> contract_inactive
        c_ended.contract_end_date = date(2026, 12, 31)
        c_ended.deleted = True
        c_ended.save(update_fields=["contract_end_date", "deleted"])
        res_del = refill_monthly_scoped_credits(g_ended, now=now)
        assert res_del["refilled"] is False
        assert res_del["reason"] == "contract_inactive"
