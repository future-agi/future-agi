"""When the payment of a contract invoice is taken back, or the invoice is voided, the
wallet commit and the scoped credits that the payment gave go too. Recording the payment
again gives back what was taken, and never more."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime
from decimal import Decimal
from threading import Barrier
from unittest.mock import patch

import pytest
from django.db import connection

from accounts.models.organization import Organization
from ee.usage.models.custom_billing import (
    ContractStatusChoices,
    CustomContractInvoice,
    OrganizationBillingContract,
    ScopedCreditGrant,
    ScopedCreditLedgerEntry,
)
from ee.usage.models.managed_credits import ManagedCreditAccount, ManagedCreditEntry
from ee.usage.services import managed_credits, reconcile
from ee.usage.services import scoped_credits as service
from ee.usage.services.funding import Bucket
from ee.usage.services.scoped_credits import (
    consume_scoped_credits,
    mark_contract_invoice_paid,
    refill_due_monthly_scoped_credits,
    revert_contract_invoice_to_unpaid,
    void_contract_invoice,
)

NOW = datetime(2026, 12, 10, 12, tzinfo=UTC)
NEXT_MONTH = datetime(2027, 1, 12, 12, tzinfo=UTC)
USD = 1_000_000

pytestmark = pytest.mark.django_db


class _Company:
    def __init__(self, *, commit=750, credit=2000, rollover=False, status=None):
        self.org = Organization.objects.create(name="Bank customer")
        self.contract = OrganizationBillingContract.objects.create(
            organization=self.org,
            plan_key="custom",
            plan_display_name="Custom",
            status=status or ContractStatusChoices.PENDING_PAYMENT,
            payment_rail="bank_transfer",
            contract_price_usd=Decimal("3000"),
            included_wallet_commit_usd=commit,
            contract_start_date=date(2026, 12, 1),
            contract_end_date=date(2027, 12, 31),
        )
        self.grant = ScopedCreditGrant.objects.create(
            organization=self.org,
            contract=self.contract,
            name="All products",
            eligible_categories=["all"],
            monthly_amount_usd=credit,
            rollover_unused=rollover,
            starts_at=datetime(2026, 12, 1, tzinfo=UTC),
        )

    def invoice(self, number, **fields):
        return CustomContractInvoice.objects.create(
            contract=self.contract,
            organization=self.org,
            invoice_number=number,
            amount_usd=3000,
            payment_rail="bank_transfer",
            status="pending_transfer",
            **{
                "due_date": date(2027, 12, 31),
                "period_start": date(2026, 12, 1),
                **fields,
            },
        )

    def pay(self, invoice, now=NOW):
        return mark_contract_invoice_paid(invoice, now=now)

    def revert(self, invoice, now=NOW):
        return revert_contract_invoice_to_unpaid(invoice, reason="returned", now=now)

    def spend_wallet(self, usd, seq=1):
        managed_credits.debit_usage(
            self.org,
            dimension="model_passthrough_usd",
            product="gateway",
            unit="usd",
            quantity=Decimal(usd),
            amount_micros=int(Decimal(usd) * USD),
            period="2026-12",
            seq=seq,
            funding_source="wallet",
            occurred_at=NOW,
            price_catalog_version="test",
        )

    def spend_credit(self, usd, key="use", now=NOW):
        found = consume_scoped_credits(
            self.org, "gateway_mcp", Decimal(usd), idempotency_key=key, now=now
        )
        return found["applied_usd"]

    @property
    def wallet(self):
        account = ManagedCreditAccount.objects.filter(organization=self.org).first()
        return Decimal(account.commit_balance_micros) / USD if account else Decimal(0)

    @property
    def account(self):
        return ManagedCreditAccount.objects.get(organization=self.org)

    @property
    def balance(self):
        account = self.account
        granted = account.promo_balance_micros + account.commit_balance_micros
        return granted + account.purchased_balance_micros - account.debt_micros

    @property
    def credit(self):
        self.grant.refresh_from_db()
        return self.grant.remaining_balance_usd

    def assert_books_are_right(self):
        assert reconcile.check_i2(org=self.org).ok
        found = reconcile.check_i5(self.org)
        assert found.ok, found.failures


class TestTakenBack:
    @pytest.mark.parametrize("then_void", [False, True])
    def test_nothing_is_left_to_spend(self, then_void):
        company = _Company()
        invoice = company.invoice("CTR-1")
        company.pay(invoice)
        assert (company.wallet, company.credit) == (750, 2000)

        result = company.revert(invoice)
        if then_void:
            void_contract_invoice(invoice, reason="other quote")

        assert (company.wallet, company.credit) == (0, 0)
        assert company.spend_credit(10) == 0
        assert company.balance == 0
        # What the gateway is told: granted less spent, so it refuses the next call.
        assert company.account.granted_total_micros == 0
        assert result["credits_taken_back"]["wallet_commit"] == {
            "entry_id": result["credits_taken_back"]["wallet_commit"]["entry_id"],
            "granted_usd": "750.00",
            "taken_back_usd": "750.00",
            "shortfall_usd": "0.00",
        }
        company.assert_books_are_right()

    def test_what_was_spent_is_no_debt_and_stands_in_the_audit(self):
        company = _Company()
        invoice = company.invoice("CTR-1")
        company.pay(invoice)
        company.spend_wallet(200)
        assert company.spend_credit(500) == 500

        company.revert(invoice)

        account = company.account
        assert (account.commit_balance_micros, account.debt_micros) == (0, 0)
        assert company.credit == 0
        invoice.refresh_from_db()
        last = invoice.audit_log[-1]
        assert last["event_type"] == "reverted_to_unpaid"
        said = last["credits_taken_back"]
        assert said["wallet_commit"]["taken_back_usd"] == "550.00"
        assert said["wallet_commit"]["shortfall_usd"] == "200.00"
        assert Decimal(said["scoped_credits"][0]["taken_back_usd"]) == 1500
        entry = ManagedCreditEntry.objects.get(
            id=said["wallet_commit"]["entry_id"], organization=company.org
        )
        assert (entry.kind, entry.amount_micros) == ("adjustment", -550 * USD)
        assert "returned" in entry.note
        company.assert_books_are_right()

    def test_all_spent(self):
        company = _Company()
        invoice = company.invoice("CTR-1")
        company.pay(invoice)
        company.spend_wallet(750)

        result = company.revert(invoice)
        void_contract_invoice(invoice)

        assert result["credits_taken_back"]["wallet_commit"]["entry_id"] is None
        assert (
            result["credits_taken_back"]["wallet_commit"]["shortfall_usd"] == "750.00"
        )
        assert company.balance == 0
        company.assert_books_are_right()

    def test_other_money_in_the_wallet_stays(self):
        company = _Company()
        invoice = company.invoice("CTR-1")
        managed_credits.grant(
            company.org, 20 * USD, idempotency_key="promo", actor=None, note="promo"
        )
        managed_credits.adjust(
            company.org,
            30 * USD,
            idempotency_key="bought",
            reason="bought",
            actor=None,
            bucket=Bucket.PURCHASED,
        )
        company.pay(invoice)

        company.revert(invoice)

        account = company.account
        assert account.promo_balance_micros == 20 * USD
        assert account.purchased_balance_micros == 30 * USD
        assert account.commit_balance_micros == 0
        company.assert_books_are_right()

    def test_credits_of_no_contract_stay(self):
        company = _Company()
        own = ScopedCreditGrant.objects.create(
            organization=company.org,
            name="Goodwill",
            eligible_categories=["all"],
            monthly_amount_usd=40,
            remaining_balance_usd=40,
            next_refill_at=NEXT_MONTH,
        )
        invoice = company.invoice("CTR-1")
        company.pay(invoice)

        company.revert(invoice)

        own.refresh_from_db()
        assert (own.active, own.remaining_balance_usd) == (True, 40)

    def test_a_contract_that_another_invoice_pays_keeps_its_credits(self):
        """Only what this payment gave goes: its wallet commit, and its own refill."""
        company = _Company()
        december = company.invoice("CTR-1")
        january = company.invoice("CTR-2", period_start=date(2027, 1, 1))
        company.pay(december)
        company.spend_wallet(100)
        company.pay(january, now=NEXT_MONTH)
        assert (company.wallet, company.credit) == (1400, 2000)

        company.revert(january, now=NEXT_MONTH)

        company.contract.refresh_from_db()
        assert company.contract.status == ContractStatusChoices.ACTIVE
        assert (company.wallet, company.credit) == (650, 0)
        assert company.grant.active is True

        company.pay(january, now=NEXT_MONTH)
        assert (company.wallet, company.credit) == (1400, 2000)
        company.assert_books_are_right()

    def test_taking_december_back_leaves_what_january_gave(self):
        company = _Company()
        december = company.invoice("CTR-1")
        january = company.invoice("CTR-2", period_start=date(2027, 1, 1))
        company.pay(december)
        company.pay(january, now=NEXT_MONTH)

        company.revert(december, now=NEXT_MONTH)

        assert (company.wallet, company.credit) == (750, 2000)

    def test_the_monthly_refill_gives_nothing_meanwhile(self):
        company = _Company()
        invoice = company.invoice("CTR-1")
        company.pay(invoice)
        company.revert(invoice)

        assert refill_due_monthly_scoped_credits(now=NEXT_MONTH)["refilled"] == 0
        assert company.credit == 0

    def test_voiding_an_invoice_that_nobody_paid_takes_nothing(self):
        """Staff can have switched the contract on by hand."""
        company = _Company(status=ContractStatusChoices.ACTIVE)
        ScopedCreditGrant.objects.filter(pk=company.grant.pk).update(
            remaining_balance_usd=300
        )

        result = void_contract_invoice(company.invoice("CTR-1"))

        assert result["voided"] is True
        assert result["credits_taken_back"] is None
        assert company.credit == 300
        assert company.grant.active is True

    @pytest.mark.parametrize("already_void", [False, True])
    def test_what_an_earlier_version_left_goes_with_the_void(self, already_void):
        company = _Company()
        invoice = company.invoice("CTR-1")
        company.pay(invoice)
        nothing = {
            "wallet_commit": None,
            "scoped_credits": [],
            "contract_was_over": False,
        }
        with patch.object(service, "_take_credits_back", return_value=nothing):
            company.revert(invoice)
        invoice.refresh_from_db()
        invoice.audit_log[-1].pop("credits_taken_back")  # it did not write that
        invoice.status = "void" if already_void else invoice.status
        invoice.save()
        assert (company.wallet, company.credit) == (750, 2000)

        result = void_contract_invoice(invoice)

        assert result["voided"] is not already_void
        assert (company.wallet, company.credit) == (0, 0)
        assert void_contract_invoice(invoice)["credits_taken_back"] is None
        company.assert_books_are_right()

    def test_all_or_nothing(self):
        company = _Company()
        invoice = company.invoice("CTR-1")
        company.pay(invoice)

        with (
            patch.object(managed_credits, "take_back", side_effect=RuntimeError),
            pytest.raises(RuntimeError),
        ):
            company.revert(invoice)

        invoice.refresh_from_db()
        assert invoice.status == "paid"
        assert (company.wallet, company.credit) == (750, 2000)


class TestPaidAgain:
    @pytest.mark.parametrize("rounds", [1, 3])
    def test_what_was_taken_comes_back_and_no_more(self, rounds):
        company = _Company()
        invoice = company.invoice("CTR-1")
        company.pay(invoice)
        company.spend_wallet(200)
        company.spend_credit(500)

        for _ in range(rounds):
            company.revert(invoice)
            assert (company.wallet, company.credit) == (0, 0)
            company.pay(invoice)
            assert (company.wallet, company.credit) == (550, 1500)
            company.pay(invoice)  # the same payment, recorded twice
            assert (company.wallet, company.credit) == (550, 1500)

        assert company.spend_credit(10, key="after") == 10
        company.assert_books_are_right()

    def test_nothing_comes_back_when_nothing_was_left(self):
        company = _Company()
        invoice = company.invoice("CTR-1")
        company.pay(invoice)
        company.spend_wallet(750)
        company.revert(invoice)

        company.pay(invoice)

        assert company.wallet == 0
        company.assert_books_are_right()

    def test_a_month_later_the_credit_is_refilled_once(self):
        company = _Company()
        invoice = company.invoice("CTR-1")
        company.pay(invoice)
        company.spend_credit(500)
        company.revert(invoice)

        company.pay(invoice, now=NEXT_MONTH)

        assert company.credit == 2000  # not 3500: it does not roll over

    def test_a_credit_that_rolls_over_keeps_its_rest(self):
        company = _Company(rollover=True)
        invoice = company.invoice("CTR-1")
        company.pay(invoice)
        company.spend_credit(500)
        company.revert(invoice)

        company.pay(invoice, now=NEXT_MONTH)

        assert company.credit == 3500

    def test_another_invoice_pays_for_the_contract_instead(self):
        company = _Company()
        first = company.invoice("CTR-1")
        company.pay(first)
        company.spend_credit(500)
        company.revert(first)
        void_contract_invoice(first)

        company.pay(company.invoice("CTR-1-B"))

        assert (company.wallet, company.credit) == (750, 1500)
        company.assert_books_are_right()

    def test_the_contract_has_another_commit_by_then(self):
        company = _Company()
        invoice = company.invoice("CTR-1")
        company.pay(invoice)
        company.revert(invoice)
        OrganizationBillingContract.objects.filter(pk=company.contract.pk).update(
            included_wallet_commit_usd=400
        )

        company.pay(invoice)

        assert company.wallet == 400

    def test_numbers_that_begin_alike_are_different_invoices(self):
        company = _Company()
        one, ten = company.invoice("CTR-1"), company.invoice("CTR-10")
        company.pay(one)
        company.pay(ten)
        assert company.wallet == 1500

        company.revert(one)

        assert company.wallet == 750


@pytest.mark.django_db(transaction=True)
class TestAtTheSameTime:
    def _together(self, *jobs):
        start = Barrier(len(jobs))

        def run(job):
            try:
                start.wait(timeout=20)
                return job()
            except ValueError as refused:
                return refused
            finally:
                connection.close()

        with ThreadPoolExecutor(len(jobs)) as pool:
            return list(pool.map(run, jobs))

    def test_many_people_take_the_same_payment_back(self):
        company = _Company()
        invoice = company.invoice("CTR-1")
        company.pay(invoice)

        answers = self._together(*[lambda: company.revert(_again(invoice))] * 8)

        assert sum(isinstance(a, dict) for a in answers) == 1
        assert (company.wallet, company.credit) == (0, 0)
        assert _taken(company) == (1, 1)
        company.assert_books_are_right()

    def test_many_people_record_it_again(self):
        company = _Company()
        invoice = company.invoice("CTR-1")
        company.pay(invoice)
        company.spend_wallet(200)
        company.revert(invoice)

        self._together(*[lambda: company.pay(_again(invoice))] * 8)

        assert (company.wallet, company.credit) == (550, 2000)
        company.assert_books_are_right()

    def test_spending_while_it_is_taken_back(self):
        company = _Company()
        invoice = company.invoice("CTR-1")
        company.pay(invoice)

        answers = self._together(
            lambda: company.revert(_again(invoice)),
            *[lambda n=n: company.spend_credit(10, key=f"use-{n}") for n in range(6)],
            *[lambda n=n: company.spend_wallet(10, seq=n) for n in range(1, 5)],
        )

        spent = sum(a for a in answers[1:7])
        said = answers[0]["credits_taken_back"]
        assert company.credit == 0
        assert Decimal(said["scoped_credits"][0]["taken_back_usd"]) == 2000 - spent
        assert company.account.commit_balance_micros == 0
        assert company.spend_credit(10, key="late") == 0
        company.assert_books_are_right()


def _again(invoice):
    return CustomContractInvoice.objects.get(pk=invoice.pk)


def _taken(company):
    wallet = ManagedCreditEntry.objects.filter(
        organization=company.org, kind="adjustment"
    )
    scoped = ScopedCreditLedgerEntry.objects.filter(
        organization=company.org, entry_type="adjust"
    )
    return wallet.count(), scoped.count()


@pytest.mark.parametrize("bucket", [Bucket.PURCHASED, Bucket.DEBT])
def test_only_granted_credit_can_be_taken_back(bucket):
    org = Organization.objects.create(name="Bought")

    with pytest.raises(managed_credits.ManagedCreditError):
        managed_credits.take_back(
            org, USD, bucket=bucket, idempotency_key="k", reason="r", actor=None
        )


def test_the_rest_of_a_credit_is_not_rounded_up():
    """The ledger takes 1.166408 and the invoice must take the same off."""
    company = _Company(status=ContractStatusChoices.ACTIVE)
    ScopedCreditGrant.objects.filter(pk=company.grant.pk).update(
        remaining_balance_usd=Decimal("1.166408")
    )

    for _replay in range(2):
        found = consume_scoped_credits(
            company.org,
            "gateway_mcp",
            Decimal("171.60"),
            idempotency_key="partly",
            now=NOW,
        )
        assert found["applied_usd"] == Decimal("1.166408")
        assert found["applied_usd"] + found["remainder_to_bill_usd"] == Decimal(
            "171.60"
        )
    assert company.credit == 0
