"""Comprehensive tests for generic bank transfer rail, manual finance controls,
payment state guards, ManagedCreditAccount commit wallet funding, scoped credit
coverage across all V2 dimensions, and multi-cadence grants.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

import pytest
from django.contrib import admin
from django.contrib.messages.storage.fallback import FallbackStorage
from django.contrib.sessions.middleware import SessionMiddleware
from django.core.exceptions import PermissionDenied
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import RequestFactory
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization import Organization
from accounts.models.user import User
from agentcc.views.managed_credits import ManagedCreditGrantView
from ee.usage.admin import (
    CreditBalanceAdmin,
    CustomContractInvoiceAdmin,
    ManagedCreditAccountAdmin,
    ManagedCreditEntryAdmin,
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
    ScopedCreditGrantCadenceChoices,
    is_bank_transfer_rail,
)
from ee.usage.models.managed_credits import ManagedCreditAccount, ManagedCreditEntry
from ee.usage.models.usage import BillingMethodChoices, CreditBalance
from ee.usage.services import managed_credits, rating, reconcile
from ee.usage.services.funding import Bucket
from ee.usage.services.scoped_credits import (
    get_org_custom_billing_summary,
    mark_contract_invoice_paid,
    mark_contract_invoice_sent,
    refill_due_monthly_scoped_credits,
    refill_monthly_scoped_credits,
    revert_contract_invoice_to_unpaid,
    void_contract_invoice,
)
from ee.usage.views.custom_billing import _sanitize_custom_billing_summary

pytestmark = pytest.mark.django_db


def _make_org(name: str) -> Organization:
    return Organization.objects.create(name=name)


def _make_user(email: str, *, is_staff: bool = True, is_superuser: bool = True) -> User:
    kwargs = {"email": email, "is_staff": is_staff, "is_superuser": is_superuser}
    field_names = {f.name for f in User._meta.get_fields()}
    if "username" in field_names:
        kwargs["username"] = email.split("@")[0] + "_" + str(abs(hash(email)) % 100000)
    return User.objects.create(**kwargs)


def _make_admin_request(user: User, post_data: dict | None = None):
    rf = RequestFactory()
    req = rf.post("/admin/", data=post_data or {})
    req.user = user
    SessionMiddleware(lambda r: None).process_request(req)
    req.session.save()
    req._messages = FallbackStorage(req)
    return req


class TestGenericBankTransferAndBackwardCompat:
    def test_canonical_bank_transfer_and_legacy_mercury_aliases(self):
        org = _make_org("GenericBankOrg")
        assert BillingMethodChoices.BANK_TRANSFER == "bank_transfer"
        assert ContractPaymentRailChoices.BANK_TRANSFER == "bank_transfer"
        assert ContractInvoicePaymentRailChoices.BANK_TRANSFER == "bank_transfer"
        assert is_bank_transfer_rail("bank_transfer") is True
        assert is_bank_transfer_rail("mercury_bank_transfer") is True
        assert is_bank_transfer_rail("stripe_invoice") is False

        contract = OrganizationBillingContract.objects.create(
            organization=org,
            plan_key=ContractPlanKeyChoices.ENTERPRISE,
            plan_display_name="Enterprise Annual",
            status=ContractStatusChoices.PENDING_PAYMENT,
            billing_cadence=ContractBillingCadenceChoices.ANNUAL,
            contract_price_usd=Decimal("48000.00"),
            payment_rail=ContractPaymentRailChoices.BANK_TRANSFER,
            bank_account_note="Operating Bank Account #42",
            wire_instructions="Routing: 123456789\nAccount: 987654321",
        )
        contract.refresh_from_db()
        assert contract.bank_account_note == "Operating Bank Account #42"
        assert contract.mercury_account_note == "Operating Bank Account #42"

        # Legacy property setter still writes to the underlying column
        contract.mercury_account_note = "Legacy Alias Note"
        contract.save(update_fields=["bank_account_note"])
        contract.refresh_from_db()
        assert contract.bank_account_note == "Legacy Alias Note"

        inv = CustomContractInvoice.objects.create(
            contract=contract,
            organization=org,
            invoice_number="CTR-GEN-001",
            amount_usd=Decimal("48000.00"),
            payment_rail=ContractInvoicePaymentRailChoices.BANK_TRANSFER,
            status=ContractInvoiceStatusChoices.PENDING_TRANSFER,
            bank_transfer_reference="WIRE-REF-991",
        )
        inv.refresh_from_db()
        assert inv.bank_transfer_reference == "WIRE-REF-991"
        assert inv.mercury_transfer_reference == "WIRE-REF-991"

        summary = get_org_custom_billing_summary(org)
        cc = summary["custom_contract"]
        assert cc["payment_rail"] == "bank_transfer"
        assert cc["payment_rail_label"] == "Bank Transfer"
        assert "Mercury" not in cc["payment_rail_label"]
        assert cc["recent_invoices"][0]["bank_transfer_reference"] == "WIRE-REF-991"
        assert cc["recent_invoices"][0]["mercury_transfer_reference"] == "WIRE-REF-991"
        assert cc["recent_invoices"][0]["payment_rail_label"] == "Bank Transfer"

        sanitized = _sanitize_custom_billing_summary(
            {
                "custom_contract": {
                    **cc,
                    "internal_notes": "secret",
                    "bank_account_note": "secret-bank",
                    "mercury_account_note": "secret-legacy",
                }
            }
        )
        assert "internal_notes" not in sanitized["custom_contract"]
        assert "bank_account_note" not in sanitized["custom_contract"]
        assert "mercury_account_note" not in sanitized["custom_contract"]

    def test_legacy_mercury_rail_rows_continue_to_work_seamlessly(self):
        org = _make_org("LegacyMercuryRowOrg")
        contract = OrganizationBillingContract.objects.create(
            organization=org,
            plan_key=ContractPlanKeyChoices.ENTERPRISE,
            plan_display_name="Legacy Enterprise",
            status=ContractStatusChoices.PENDING_PAYMENT,
            billing_cadence=ContractBillingCadenceChoices.QUARTERLY,
            contract_price_usd=Decimal("15000.00"),
            payment_rail=ContractPaymentRailChoices.MERCURY_BANK_TRANSFER,
            mercury_account_note="Legacy Note",
        )
        inv = CustomContractInvoice.objects.create(
            contract=contract,
            organization=org,
            invoice_number="CTR-LEG-001",
            amount_usd=Decimal("15000.00"),
            payment_rail=ContractInvoicePaymentRailChoices.MERCURY_BANK_TRANSFER,
            status=ContractInvoiceStatusChoices.DRAFT,
        )
        sent_res = mark_contract_invoice_sent(inv, send_email=False)
        assert sent_res["status"] == ContractInvoiceStatusChoices.PENDING_TRANSFER

        paid_res = mark_contract_invoice_paid(inv, mercury_reference="LEGACY-REF-77")
        assert paid_res["invoice"].bank_transfer_reference == "LEGACY-REF-77"
        assert paid_res["contract"].status == ContractStatusChoices.ACTIVE

        summary = get_org_custom_billing_summary(org)
        assert summary["custom_contract"]["payment_rail_label"] == "Bank Transfer"
        assert "Mercury" not in summary["custom_contract"]["payment_rail_label"]


class TestManualBankTransferFinanceControlsAndGuards:
    def test_full_admin_lifecycle_send_pay_revert_void_with_audit_history(self):
        org = _make_org("FinanceLifecycleOrg")
        creator = _make_user("creator@futureagi.com")
        finance = _make_user("finance@futureagi.com")

        contract = OrganizationBillingContract.objects.create(
            organization=org,
            plan_key=ContractPlanKeyChoices.ENTERPRISE,
            plan_display_name="Enterprise Custom",
            status=ContractStatusChoices.PENDING_PAYMENT,
            billing_cadence=ContractBillingCadenceChoices.QUARTERLY,
            contract_price_usd=Decimal("25000.00"),
            payment_rail=ContractPaymentRailChoices.BANK_TRANSFER,
            wire_instructions="Bank: Test Bank\nRouting: 000111222",
        )
        inv = CustomContractInvoice.objects.create(
            contract=contract,
            organization=org,
            invoice_number="CTR-FIN-001",
            amount_usd=Decimal("25000.00"),
            payment_rail=ContractInvoicePaymentRailChoices.BANK_TRANSFER,
            status=ContractInvoiceStatusChoices.DRAFT,
            due_date=date(2027, 2, 15),
            recorded_by=creator,
        )
        inv_admin = CustomContractInvoiceAdmin(CustomContractInvoice, admin.site)
        qs = CustomContractInvoice.objects.filter(pk=inv.pk)

        # 1. Mark Sent / Pending Bank Transfer & send email
        with patch(
            "ee.usage.services.scoped_credits._send_contract_invoice_email",
            return_value=True,
        ) as mock_email:
            req_send = _make_admin_request(
                finance, {"action_note": "Issued to AP contact"}
            )
            inv_admin.action_mark_sent_pending_transfer(req_send, qs)
            mock_email.assert_called_once()

        inv.refresh_from_db()
        assert inv.status == ContractInvoiceStatusChoices.PENDING_TRANSFER
        assert inv.recorded_by_id == creator.id
        assert len(inv.audit_log) == 1
        assert inv.audit_log[0]["event_type"] == "marked_sent_pending_transfer"
        assert inv.audit_log[0]["actor_email"] == "finance@futureagi.com"

        # 2. Mark Paid with custom paid_at, transfer_reference, and note without overwriting recorded_by
        req_pay = _make_admin_request(
            finance,
            {
                "paid_at": "2027-01-20T15:30:00Z",
                "transfer_reference": "ACH-998877",
                "action_note": "Verified in bank statement",
            },
        )
        inv_admin.action_mark_paid_and_activate(req_pay, qs)
        inv.refresh_from_db()
        contract.refresh_from_db()
        assert inv.status == ContractInvoiceStatusChoices.PAID
        assert inv.paid_at == datetime(2027, 1, 20, 15, 30, 0, tzinfo=UTC)
        assert inv.bank_transfer_reference == "ACH-998877"
        assert inv.recorded_by_id == creator.id
        assert contract.status == ContractStatusChoices.ACTIVE
        assert len(inv.audit_log) == 2
        assert inv.audit_log[1]["event_type"] == "marked_paid"
        assert inv.audit_log[1]["transfer_reference"] == "ACH-998877"

        # Voiding a paid invoice is refused
        with pytest.raises(ValueError, match="Cannot void a paid"):
            void_contract_invoice(inv, reason="mistake", actor=finance)

        # 3. Revert misclicked/bounced payment back to pending_transfer (future due date)
        with patch(
            "django.utils.timezone.now",
            return_value=datetime(2027, 1, 22, 12, 0, tzinfo=UTC),
        ):
            req_rev = _make_admin_request(
                finance, {"action_note": "Wire returned by bank"}
            )
            inv_admin.action_revert_to_unpaid(req_rev, qs)
        inv.refresh_from_db()
        contract.refresh_from_db()
        assert inv.status == ContractInvoiceStatusChoices.PENDING_TRANSFER
        assert inv.paid_at is None
        assert contract.status == ContractStatusChoices.PENDING_PAYMENT
        assert len(inv.audit_log) == 3
        assert inv.audit_log[2]["event_type"] == "reverted_to_unpaid"
        assert inv.audit_log[2]["prior_paid_at"] == "2027-01-20T15:30:00+00:00"
        assert inv.audit_log[2]["reason"] == "Wire returned by bank"

        # 4. Void unpaid invoice
        req_void = _make_admin_request(finance, {"action_note": "Superseded invoice"})
        inv_admin.action_void_invoice(req_void, qs)
        inv.refresh_from_db()
        assert inv.status == ContractInvoiceStatusChoices.VOID
        assert len(inv.audit_log) == 4
        assert inv.audit_log[3]["event_type"] == "voided"
        assert inv.audit_log[3]["previous_status"] == "pending_transfer"

    def test_revert_past_due_invoice_transitions_to_overdue_and_keeps_active_if_other_paid(
        self,
    ):
        org = _make_org("OverdueRevertOrg")
        finance = _make_user("fin-rev@futureagi.com")
        contract = OrganizationBillingContract.objects.create(
            organization=org,
            plan_key=ContractPlanKeyChoices.ENTERPRISE,
            plan_display_name="Enterprise",
            status=ContractStatusChoices.ACTIVE,
            payment_rail=ContractPaymentRailChoices.BANK_TRANSFER,
        )
        CustomContractInvoice.objects.create(
            contract=contract,
            organization=org,
            invoice_number="CTR-OLD-PAID",
            amount_usd=Decimal("10000.00"),
            payment_rail=ContractInvoicePaymentRailChoices.BANK_TRANSFER,
            status=ContractInvoiceStatusChoices.PAID,
            paid_at=datetime(2026, 11, 1, tzinfo=UTC),
        )
        inv2 = CustomContractInvoice.objects.create(
            contract=contract,
            organization=org,
            invoice_number="CTR-REV-OVERDUE",
            amount_usd=Decimal("10000.00"),
            payment_rail=ContractInvoicePaymentRailChoices.BANK_TRANSFER,
            status=ContractInvoiceStatusChoices.PAID,
            due_date=date(2026, 12, 1),
            paid_at=datetime(2026, 12, 10, tzinfo=UTC),
        )
        res = revert_contract_invoice_to_unpaid(
            inv2,
            reason="ACH bounce",
            actor=finance,
            now=datetime(2026, 12, 15, tzinfo=UTC),
        )
        inv2.refresh_from_db()
        contract.refresh_from_db()
        assert res["status"] == ContractInvoiceStatusChoices.OVERDUE
        assert inv2.status == ContractInvoiceStatusChoices.OVERDUE
        assert res["contract_reverted"] is False
        assert contract.status == ContractStatusChoices.ACTIVE

    def test_non_finance_staff_blocked_from_all_four_invoice_actions(self):
        _make_org("NonFinanceGuardOrg")
        staff = _make_user("viewonly@futureagi.com", is_staff=True, is_superuser=False)
        req = _make_admin_request(staff)
        inv_admin = CustomContractInvoiceAdmin(CustomContractInvoice, admin.site)
        actions = inv_admin.get_actions(req)
        for name in (
            "action_mark_sent_pending_transfer",
            "action_mark_paid_and_activate",
            "action_revert_to_unpaid",
            "action_void_invoice",
        ):
            assert name not in actions
            with pytest.raises(PermissionDenied):
                getattr(inv_admin, name)(req, CustomContractInvoice.objects.none())

    def test_state_guards_reject_void_invoice_and_never_reactivate_canceled_or_expired(
        self,
    ):
        # 1. Void invoice rejected
        org_void = _make_org("VoidGuardOrg")
        c_void = OrganizationBillingContract.objects.create(
            organization=org_void,
            status=ContractStatusChoices.PENDING_PAYMENT,
            payment_rail=ContractPaymentRailChoices.BANK_TRANSFER,
            included_wallet_commit_usd=Decimal("2000.00"),
        )
        inv_void = CustomContractInvoice.objects.create(
            contract=c_void,
            organization=org_void,
            invoice_number="CTR-VOID-1",
            amount_usd=Decimal("5000.00"),
            payment_rail=ContractInvoicePaymentRailChoices.BANK_TRANSFER,
            status=ContractInvoiceStatusChoices.VOID,
        )
        with pytest.raises(ValueError, match="Cannot mark a void contract invoice"):
            mark_contract_invoice_paid(inv_void)
        c_void.refresh_from_db()
        assert c_void.status == ContractStatusChoices.PENDING_PAYMENT
        assert not ManagedCreditAccount.objects.filter(organization=org_void).exists()

        # 2. Canceled contract MUST NOT reactivate or fund credits
        org_can = _make_org("CanceledGuardOrg")
        c_can = OrganizationBillingContract.objects.create(
            organization=org_can,
            status=ContractStatusChoices.CANCELED,
            payment_rail=ContractPaymentRailChoices.BANK_TRANSFER,
            included_wallet_commit_usd=Decimal("3000.00"),
        )
        g_can = ScopedCreditGrant.objects.create(
            organization=org_can,
            contract=c_can,
            name="Canceled Grant",
            eligible_categories=["all"],
            monthly_amount_usd=Decimal("1000.00"),
            remaining_balance_usd=Decimal("0.00"),
        )
        inv_can = CustomContractInvoice.objects.create(
            contract=c_can,
            organization=org_can,
            invoice_number="CTR-CAN-1",
            amount_usd=Decimal("5000.00"),
            payment_rail=ContractInvoicePaymentRailChoices.BANK_TRANSFER,
            status=ContractInvoiceStatusChoices.PENDING_TRANSFER,
        )
        res_can = mark_contract_invoice_paid(inv_can)
        c_can.refresh_from_db()
        g_can.refresh_from_db()
        assert res_can["invoice"].status == ContractInvoiceStatusChoices.PAID
        assert res_can["contract_activated"] is False
        assert res_can["activation_blocked_reason"] == "contract_canceled"
        assert c_can.status == ContractStatusChoices.CANCELED
        assert g_can.remaining_balance_usd == Decimal("0.00")
        assert res_can["wallet_commit_grant"] is None
        assert not ManagedCreditAccount.objects.filter(organization=org_can).exists()

        # 3. Expired contract (explicit status OR contract_end_date < today) MUST NOT reactivate
        for idx, (status_val, end_dt) in enumerate(
            [
                (ContractStatusChoices.EXPIRED, None),
                (ContractStatusChoices.PENDING_PAYMENT, date(2026, 1, 1)),
            ]
        ):
            org_exp = _make_org(f"ExpiredGuardOrg-{idx}")
            c_exp = OrganizationBillingContract.objects.create(
                organization=org_exp,
                status=status_val,
                contract_end_date=end_dt,
                payment_rail=ContractPaymentRailChoices.BANK_TRANSFER,
                included_wallet_commit_usd=Decimal("4000.00"),
            )
            g_exp = ScopedCreditGrant.objects.create(
                organization=org_exp,
                contract=c_exp,
                name="Expired Grant",
                eligible_categories=["all"],
                monthly_amount_usd=Decimal("1000.00"),
                remaining_balance_usd=Decimal("0.00"),
            )
            inv_exp = CustomContractInvoice.objects.create(
                contract=c_exp,
                organization=org_exp,
                invoice_number=f"CTR-EXP-{idx}",
                amount_usd=Decimal("5000.00"),
                payment_rail=ContractInvoicePaymentRailChoices.BANK_TRANSFER,
                status=ContractInvoiceStatusChoices.PENDING_TRANSFER,
            )
            res_exp = mark_contract_invoice_paid(
                inv_exp, now=datetime(2026, 6, 1, tzinfo=UTC)
            )
            c_exp.refresh_from_db()
            g_exp.refresh_from_db()
            assert res_exp["contract_activated"] is False
            assert res_exp["activation_blocked_reason"] == "contract_expired"
            assert c_exp.status == status_val
            assert g_exp.remaining_balance_usd == Decimal("0.00")
            assert res_exp["wallet_commit_grant"] is None


class TestManagedCreditCommitWalletAdminApiCliAndContractFunding:
    def test_managed_credit_admin_registration_grant_action_and_legacy_label(self):
        assert ManagedCreditAccount in admin.site._registry
        assert ManagedCreditEntry in admin.site._registry
        assert isinstance(
            admin.site._registry[ManagedCreditAccount], ManagedCreditAccountAdmin
        )
        assert isinstance(
            admin.site._registry[ManagedCreditEntry], ManagedCreditEntryAdmin
        )

        cb_admin = CreditBalanceAdmin(CreditBalance, admin.site)
        assert "LEGACY" in cb_admin.legacy_notice
        assert "LEGACY" in cb_admin.legacy_status_label(None)

        org = _make_org("AdminWalletOrg")
        finance = _make_user("wallet-fin@futureagi.com")
        # Seed account with $10 promo
        managed_credits.grant(
            org,
            10_000_000,
            idempotency_key="seed-promo",
            actor=finance,
            note="seed",
            bucket=Bucket.PROMO,
        )
        acct = ManagedCreditAccount.objects.get(organization=org)
        acct_admin = ManagedCreditAccountAdmin(ManagedCreditAccount, admin.site)
        assert acct_admin.has_add_permission(_make_admin_request(finance)) is False
        assert acct_admin.has_delete_permission(_make_admin_request(finance)) is False

        # Grant $2,500 commit with expires_at
        req_commit = _make_admin_request(
            finance,
            {
                "grant_amount_usd": "2500.00",
                "grant_bucket": "commit",
                "grant_expires_at": "2027-12-31T23:59:59Z",
                "grant_note": "Annual commit",
            },
        )
        acct_admin.action_grant_wallet_credits(
            req_commit, ManagedCreditAccount.objects.filter(pk=acct.pk)
        )
        # Grant $500 topup (purchased)
        req_topup = _make_admin_request(
            finance,
            {
                "grant_amount_usd": "500.00",
                "grant_bucket": "topup",
                "grant_note": "Wire topup",
            },
        )
        acct_admin.action_grant_wallet_credits(
            req_topup, ManagedCreditAccount.objects.filter(pk=acct.pk)
        )
        acct.refresh_from_db()
        assert acct.promo_balance_micros == 10_000_000
        assert acct.commit_balance_micros == 2_500_000_000
        assert acct.purchased_balance_micros == 500_000_000
        assert acct_admin.commit_balance_display(acct) == "$2,500.00"
        assert acct_admin.purchased_balance_display(acct) == "$500.00"
        assert acct_admin.available_balance_display(acct) == "$3,010.00"
        assert reconcile.check_i5(org).ok

    def test_managed_credit_grant_view_exposes_bucket_and_expires_at(self):
        org = _make_org("GrantViewBucketOrg")
        staff = _make_user("staff-grant@futureagi.com")
        rf = APIRequestFactory()
        view = ManagedCreditGrantView.as_view()

        # 1. Commit bucket with expires_at
        req1 = rf.post(
            "/agentcc/managed-credits/grant/",
            {
                "org_id": str(org.id),
                "amount_usd": "1000.00",
                "note": "Enterprise commit",
                "idempotency_key": "api-commit-1",
                "bucket": "commit",
                "expires_at": "2027-12-31T23:59:59Z",
            },
            format="json",
        )
        force_authenticate(req1, user=staff)
        res1 = view(req1)
        assert res1.status_code == 201

        # 2. Topup bucket (fills purchased)
        req2 = rf.post(
            "/agentcc/managed-credits/grant/",
            {
                "org_id": str(org.id),
                "amount_usd": "250.00",
                "note": "Manual wire topup",
                "idempotency_key": "api-topup-1",
                "bucket": "topup",
            },
            format="json",
        )
        force_authenticate(req2, user=staff)
        res2 = view(req2)
        assert res2.status_code == 201

        # 3. Topup bucket with expires_at is rejected (400)
        req3 = rf.post(
            "/agentcc/managed-credits/grant/",
            {
                "org_id": str(org.id),
                "amount_usd": "100.00",
                "note": "Invalid",
                "idempotency_key": "api-topup-bad",
                "bucket": "topup",
                "expires_at": "2027-12-31T23:59:59Z",
            },
            format="json",
        )
        force_authenticate(req3, user=staff)
        res3 = view(req3)
        assert res3.status_code == 400

        acct = ManagedCreditAccount.objects.get(organization=org)
        assert acct.commit_balance_micros == 1_000_000_000
        assert acct.purchased_balance_micros == 250_000_000
        commit_entry = ManagedCreditEntry.objects.get(
            organization=org, funded_commit_micros=1_000_000_000
        )
        assert commit_entry.expires_at == datetime(2027, 12, 31, 23, 59, 59, tzinfo=UTC)
        assert reconcile.check_i5(org).ok

    def test_cli_agentcc_managed_credits_supports_bucket_and_expires_at(self):
        org = _make_org("CliBucketOrg")
        out = StringIO()
        call_command(
            "agentcc_managed_credits",
            str(org.id),
            "--grant",
            "750.00",
            "--bucket",
            "commit",
            "--expires-at",
            "2027-06-30T23:59:59Z",
            "--note",
            "CLI commit grant",
            stdout=out,
        )
        assert "granted $750.000000 (commit)" in out.getvalue()

        out2 = StringIO()
        call_command(
            "agentcc_managed_credits",
            str(org.id),
            "--grant",
            "125.00",
            "--bucket",
            "topup",
            "--note",
            "CLI wire topup",
            stdout=out2,
        )
        assert "granted $125.000000 (topup)" in out2.getvalue()

        with pytest.raises(CommandError, match="cannot be set with --bucket topup"):
            call_command(
                "agentcc_managed_credits",
                str(org.id),
                "--grant",
                "50.00",
                "--bucket",
                "topup",
                "--expires-at",
                "2027-06-30",
                "--note",
                "Bad",
            )

        acct = ManagedCreditAccount.objects.get(organization=org)
        assert acct.commit_balance_micros == 750_000_000
        assert acct.purchased_balance_micros == 125_000_000
        assert reconcile.check_i5(org).ok

    def test_contract_invoice_paid_funds_commit_wallet_idempotently(self):
        org = _make_org("ContractCommitFundingOrg")
        finance = _make_user("commit-fin@futureagi.com")
        contract = OrganizationBillingContract.objects.create(
            organization=org,
            plan_key=ContractPlanKeyChoices.ENTERPRISE,
            plan_display_name="Enterprise Commit",
            status=ContractStatusChoices.PENDING_PAYMENT,
            billing_cadence=ContractBillingCadenceChoices.ANNUAL,
            contract_price_usd=Decimal("50000.00"),
            payment_rail=ContractPaymentRailChoices.BANK_TRANSFER,
            included_wallet_commit_usd=Decimal("20000.00"),
            contract_start_date=date(2027, 1, 1),
            contract_end_date=date(2027, 12, 31),
        )
        inv = CustomContractInvoice.objects.create(
            contract=contract,
            organization=org,
            invoice_number="CTR-COMMIT-2027",
            amount_usd=Decimal("50000.00"),
            payment_rail=ContractInvoicePaymentRailChoices.BANK_TRANSFER,
            status=ContractInvoiceStatusChoices.PENDING_TRANSFER,
            period_start=date(2027, 1, 1),
            period_end=date(2027, 12, 31),
        )
        # Before payment confirmation: zero wallet credits
        assert not ManagedCreditAccount.objects.filter(organization=org).exists()

        res1 = mark_contract_invoice_paid(
            inv,
            transfer_reference="WIRE-50K",
            actor=finance,
            now=datetime(2027, 1, 5, 10, 0, tzinfo=UTC),
        )
        assert res1["wallet_commit_grant"]["created"] is True
        assert res1["wallet_commit_grant"]["bucket"] == "commit"
        assert res1["wallet_commit_grant"]["amount_usd"] == "20000.00"
        acct = ManagedCreditAccount.objects.get(organization=org)
        assert acct.commit_balance_micros == 20_000_000_000

        # Replay is 100% idempotent — never double-funds
        res2 = mark_contract_invoice_paid(
            inv,
            transfer_reference="WIRE-50K",
            actor=finance,
            now=datetime(2027, 1, 5, 10, 5, tzinfo=UTC),
        )
        assert res2["wallet_commit_grant"]["created"] is False
        acct.refresh_from_db()
        assert acct.commit_balance_micros == 20_000_000_000
        assert reconcile.check_i5(org).ok


class TestScopedCreditAllCoverageAndCadences:
    @pytest.mark.parametrize(
        "dimension,expected_category",
        [
            ("ai_feature_usd", "all"),
            ("platform", "all"),
            ("postgres_cu_hours", "deployments"),
            ("postgres_storage_gb_month", "deployments"),
            ("kv_commands", "deployments"),
            ("kv_storage_gb_month", "deployments"),
            ("object_storage_gb_month", "deployments"),
            ("trigger_events", "gateway_mcp"),
            ("kept_files_gb_month", "sandboxes"),
            ("model_passthrough_usd", "gateway_mcp"),
            ("paid_tool_upstream_usd", "gateway_mcp"),
        ],
    )
    def test_all_v2_dimensions_map_and_are_covered_by_all_grant_not_narrow(
        self, dimension, expected_category
    ):
        assert rating.product_to_credit_category(dimension) == expected_category

        # Narrow Startup grant (observe + evaluate) must NOT cover any of these
        org_narrow = _make_org(f"Narrow-{dimension}")
        ScopedCreditGrant.objects.create(
            organization=org_narrow,
            name="Startup Observe+Eval",
            eligible_categories=["observe", "evaluate"],
            monthly_amount_usd=Decimal("1000.00"),
            remaining_balance_usd=Decimal("1000.00"),
            active=True,
        )
        res_narrow = rating.apply_scoped_credits_to_product_charge(
            org_narrow,
            product=dimension,
            amount_usd=Decimal("25.00"),
            idempotency_key=f"narrow:{dimension}",
        )
        assert res_narrow["scoped_credits_applied_usd"] == Decimal("0.00")
        assert res_narrow["net_amount_usd"] == Decimal("25.00")

        # "all" grant MUST cover every one of these dimensions
        org_all = _make_org(f"All-{dimension}")
        ScopedCreditGrant.objects.create(
            organization=org_all,
            name="All Products Grant",
            eligible_categories=["all"],
            monthly_amount_usd=Decimal("1000.00"),
            remaining_balance_usd=Decimal("1000.00"),
            active=True,
        )
        res_all = rating.apply_scoped_credits_to_product_charge(
            org_all,
            product=dimension,
            amount_usd=Decimal("25.00"),
            idempotency_key=f"all:{dimension}",
        )
        assert res_all["scoped_credits_applied_usd"] == Decimal("25.00")
        assert res_all["net_amount_usd"] == Decimal("0.00")

    def test_quarterly_annual_and_one_time_cadences_grant_only_after_payment(self):
        org = _make_org("CadenceTimingOrg")
        contract = OrganizationBillingContract.objects.create(
            organization=org,
            plan_key=ContractPlanKeyChoices.ENTERPRISE,
            plan_display_name="Enterprise Multi-Cadence",
            status=ContractStatusChoices.PENDING_PAYMENT,
            billing_cadence=ContractBillingCadenceChoices.ANNUAL,
            contract_price_usd=Decimal("36000.00"),
            payment_rail=ContractPaymentRailChoices.BANK_TRANSFER,
            contract_start_date=date(2027, 1, 1),
            contract_end_date=date(2028, 12, 31),
        )
        q_grant = ScopedCreditGrant.objects.create(
            organization=org,
            contract=contract,
            name="Quarterly Observe Grant",
            eligible_categories=["observe"],
            grant_cadence=ScopedCreditGrantCadenceChoices.QUARTERLY,
            monthly_amount_usd=Decimal("3000.00"),
            remaining_balance_usd=Decimal("0.00"),
            rollover_unused=False,
            total_months=6,
            active=True,
        )
        a_grant = ScopedCreditGrant.objects.create(
            organization=org,
            contract=contract,
            name="Annual Evaluate Grant",
            eligible_categories=["evaluate"],
            grant_cadence=ScopedCreditGrantCadenceChoices.ANNUAL,
            monthly_amount_usd=Decimal("12000.00"),
            remaining_balance_usd=Decimal("0.00"),
            rollover_unused=False,
            total_months=24,
            active=True,
        )
        upfront_grant = ScopedCreditGrant.objects.create(
            organization=org,
            contract=contract,
            name="Upfront All-Platform Grant",
            eligible_categories=["all"],
            grant_cadence=ScopedCreditGrantCadenceChoices.ONE_TIME,
            monthly_amount_usd=Decimal("5000.00"),
            remaining_balance_usd=Decimal("0.00"),
            active=True,
        )

        jan = datetime(2027, 1, 10, 12, 0, tzinfo=UTC)
        # Before payment confirmation: ZERO grants refilled
        for g in (q_grant, a_grant, upfront_grant):
            pre = refill_monthly_scoped_credits(g, now=jan)
            assert pre["refilled"] is False
            assert pre["reason"] == "contract_inactive"
            g.refresh_from_db()
            assert g.remaining_balance_usd == Decimal("0.00")

        # Mark bank-transfer invoice paid -> activates contract & funds all 3 grants immediately
        inv = CustomContractInvoice.objects.create(
            contract=contract,
            organization=org,
            invoice_number="CTR-CAD-001",
            amount_usd=Decimal("36000.00"),
            payment_rail=ContractInvoicePaymentRailChoices.BANK_TRANSFER,
            status=ContractInvoiceStatusChoices.PENDING_TRANSFER,
        )
        mark_contract_invoice_paid(inv, transfer_reference="WIRE-CAD", now=jan)
        q_grant.refresh_from_db()
        a_grant.refresh_from_db()
        upfront_grant.refresh_from_db()

        assert q_grant.remaining_balance_usd == Decimal("3000.00")
        assert q_grant.months_granted == 3
        assert q_grant.next_refill_at == datetime(2027, 4, 10, 12, 0, tzinfo=UTC)

        assert a_grant.remaining_balance_usd == Decimal("12000.00")
        assert a_grant.months_granted == 12
        assert a_grant.next_refill_at == datetime(2028, 1, 10, 12, 0, tzinfo=UTC)

        assert upfront_grant.remaining_balance_usd == Decimal("5000.00")
        assert upfront_grant.months_granted == 1
        assert upfront_grant.next_refill_at is None

        # Feb (+1 month): quarterly & annual refuse as not_due_yet; one_time refuses permanently
        feb = datetime(2027, 2, 10, 12, 0, tzinfo=UTC)
        assert (
            refill_monthly_scoped_credits(q_grant, now=feb)["reason"] == "not_due_yet"
        )
        assert (
            refill_monthly_scoped_credits(a_grant, now=feb)["reason"] == "not_due_yet"
        )
        assert (
            refill_monthly_scoped_credits(upfront_grant, now=feb)["reason"]
            == "already_granted_one_time"
        )
        batch_feb = refill_due_monthly_scoped_credits(now=feb)
        assert batch_feb["refilled"] == 0

        # Apr (+3 months): quarterly refills to 6/6 total_months; annual still not due; one_time never refills
        apr = datetime(2027, 4, 10, 12, 0, tzinfo=UTC)
        batch_apr = refill_due_monthly_scoped_credits(now=apr)
        assert batch_apr["refilled"] == 1
        q_grant.refresh_from_db()
        assert q_grant.months_granted == 6

        # Jul (+6 months): quarterly hits total_months_reached
        jul = datetime(2027, 7, 10, 12, 0, tzinfo=UTC)
        assert (
            refill_monthly_scoped_credits(q_grant, now=jul)["reason"]
            == "total_months_reached"
        )

        # Jan 2028 (+12 months): annual refills for Year 2
        jan_next = datetime(2028, 1, 10, 12, 0, tzinfo=UTC)
        res_a2 = refill_monthly_scoped_credits(a_grant, now=jan_next)
        assert res_a2["refilled"] is True
        assert res_a2["months_granted"] == 24
