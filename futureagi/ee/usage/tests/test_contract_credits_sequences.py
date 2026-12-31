"""Sequences of payments, reverts and voids of several invoices of one contract, and
what happens beside them. Each one left credit too much, too little or an error once."""

import threading
import time
from datetime import UTC, date, datetime
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.db import connection, transaction

from ee.usage.models.custom_billing import (
    CustomContractInvoice,
    OrganizationBillingContract,
    ScopedCreditGrant,
)
from ee.usage.services import managed_credits, reconcile
from ee.usage.services import scoped_credits as service
from ee.usage.services.funding import Bucket
from ee.usage.services.gateway_push import granted_value
from ee.usage.services.scoped_credits import (
    consume_scoped_credits,
    refill_due_monthly_scoped_credits,
    void_contract_invoice,
)
from ee.usage.tests.test_contract_credits_taken_back import (
    NEXT_MONTH,
    NOW,
    USD,
    _again,
    _Company,
)

FEB = datetime(2027, 2, 14, 12, tzinfo=UTC)
JAN1 = date(2027, 1, 1)
pytestmark = pytest.mark.django_db


def books(c):
    c.assert_books_are_right()
    assert reconcile.check_i1(org=c.org).ok
    a = c.account
    from ee.usage.services.money_freeze import freeze_reason_for

    frozen = bool(freeze_reason_for(c.org.pk, debt_micros=a.debt_micros))
    assert granted_value(
        a.granted_total_micros, a.platform_spend_micros, a.settled_spend_micros, frozen
    ) == reconcile._expected_granted(c.org, reconcile._sums(c.org))


def test_job_between_then_paid_again():
    c = _Company()
    a, b = c.invoice("A"), c.invoice("B", period_start=JAN1)
    c.pay(a)
    c.pay(b, now=NEXT_MONTH)
    c.revert(b, now=NEXT_MONTH)
    assert c.credit == 0
    assert refill_due_monthly_scoped_credits(now=FEB)["refilled"] == 1
    assert c.credit == 2000
    c.pay(b, now=FEB)
    books(c)
    assert c.credit == 2000, f"NON-ROLLOVER 2000/month shows {c.credit}"


def test_rollover_unpaid_invoice_credit_comes_with_other():
    c = _Company(rollover=True)
    a, b = c.invoice("A"), c.invoice("B", period_start=JAN1)
    c.pay(a)
    c.pay(b, now=NEXT_MONTH)
    assert c.credit == 4000
    c.revert(b, now=NEXT_MONTH)
    c.revert(a, now=NEXT_MONTH)
    void_contract_invoice(a, now=NEXT_MONTH)
    c.pay(b, now=NEXT_MONTH)
    assert c.credit == 2000, f"only B paid, A void, credit {c.credit}"


def test_other_order():
    c = _Company(rollover=True)
    a, b = c.invoice("A"), c.invoice("B", period_start=JAN1)
    c.pay(a)
    c.pay(b, now=NEXT_MONTH)
    c.revert(a, now=NEXT_MONTH)
    void_contract_invoice(a, now=NEXT_MONTH)
    c.revert(b, now=NEXT_MONTH)
    c.pay(b, now=NEXT_MONTH)
    assert c.credit == 2000, f"only B paid, A void, credit {c.credit}"


def test_first_bounced_and_void_then_january_paid():
    c = _Company(rollover=True)
    a, b = c.invoice("A"), c.invoice("B", period_start=JAN1)
    c.pay(a)
    c.revert(a)
    void_contract_invoice(a)
    c.pay(b, now=NEXT_MONTH)
    assert c.credit == 2000, f"A bounced and void, B paid, credit {c.credit}"


def test_replacement_reverted_takes_nothing():
    c = _Company()
    a, b = c.invoice("A"), c.invoice("B", period_start=JAN1)
    c.pay(a)
    c.pay(b, now=NEXT_MONTH)
    c.revert(b, now=NEXT_MONTH)
    void_contract_invoice(b, now=NEXT_MONTH)
    b2 = c.invoice("B2", period_start=JAN1)
    c.pay(b2, now=NEXT_MONTH)
    assert c.credit == 2000
    r = c.revert(b2, now=NEXT_MONTH)
    assert c.credit == 0, (
        f"B void, B2 unpaid, credit {c.credit}, "
        f"said {r['credits_taken_back']['scoped_credits']}"
    )


def test_replacement_paid_before_revert():
    c = _Company()
    a = c.invoice("A")
    c.pay(a)
    a2 = c.invoice("A2")
    c.pay(a2)
    c.revert(a)
    void_contract_invoice(a)
    assert c.wallet == 750
    assert c.credit == 2000, f"A2 is paid for the period, credit {c.credit}"


def test_grant_removed_by_staff_then_paid_again():
    c = _Company()
    a = c.invoice("A")
    c.pay(a)
    c.revert(a)
    c.grant.refresh_from_db()
    c.grant.delete()
    c.pay(a)
    a.refresh_from_db()
    assert a.status == "paid"


def test_grant_removed_any_other_invoice():
    c = _Company()
    a = c.invoice("A")
    c.pay(a)
    c.revert(a)
    void_contract_invoice(a)
    c.grant.refresh_from_db()
    c.grant.delete()
    c.pay(c.invoice("NEW", period_start=JAN1), now=NEXT_MONTH)


def test_admin_inline_lets_staff_remove_a_grant(rf, django_user_model):
    from django.contrib import admin as dj

    from ee.usage.admin import ScopedCreditGrantInline

    c = _Company()
    c.pay(c.invoice("A"))
    req = rf.get("/")
    req.user = django_user_model(is_superuser=True, is_staff=True, is_active=True)
    fs = ScopedCreditGrantInline(OrganizationBillingContract, dj.site).get_formset(
        req, c.contract
    )
    form = fs.form(instance=c.grant)
    form.cleaned_data = {"DELETE": True}
    form._errors = {}
    form.hand_clean_DELETE()
    assert fs.can_delete and not form._errors, form._errors


def test_debt_blocks_the_new_payment():
    c = _Company()
    a = c.invoice("A")
    c.pay(a)
    c.revert(a)
    c.spend_wallet(5)  # a call that was running is settled
    assert c.account.debt_micros == 5 * USD
    c.pay(a)
    a.refresh_from_db()
    assert a.status == "paid"
    assert c.wallet == 745


def test_first_payment_with_debt():
    c = _Company()
    managed_credits.ensure_account(c.org) if hasattr(
        managed_credits, "ensure_account"
    ) else None
    c.spend_wallet(5)
    c.pay(c.invoice("A"))


@pytest.mark.parametrize("how", ["canceled", "expired", "ended"])
def test_closed_contract_misclick(how):
    c = _Company()
    a = c.invoice("A")
    c.pay(a)
    c.spend_wallet(200)
    q = OrganizationBillingContract.objects.filter(pk=c.contract.pk)
    if how == "ended":
        q.update(contract_end_date=date(2026, 12, 9))
    else:
        q.update(status=how)
    before = (c.wallet, c.credit)
    c.revert(a)
    c.pay(a)
    assert (c.wallet, c.credit) == before, f"{before} -> {(c.wallet, c.credit)}"


def test_extra_invoice_happens_to_carry_the_refill():
    c = _Company()
    year = c.invoice("YEAR", period_end=date(2027, 11, 30))
    c.pay(year)
    extra = c.invoice("SEATS", period_start=None)
    c.pay(extra, now=NEXT_MONTH)
    c.revert(extra, now=NEXT_MONTH)
    refill_due_monthly_scoped_credits(now=NEXT_MONTH)
    assert c.credit == 2000, f"year is paid, January credit {c.credit}"


@pytest.mark.parametrize("cadence", ["one_time", "quarterly"])
@pytest.mark.parametrize("rollover", [False, True])
def test_cadences_round_trip(cadence, rollover):
    c = _Company(rollover=rollover)
    ScopedCreditGrant.objects.filter(pk=c.grant.pk).update(grant_cadence=cadence)
    a, b = c.invoice("A"), c.invoice("B", period_start=JAN1)
    c.pay(a)
    c.spend_credit(300)
    for _ in range(3):
        c.revert(a)
        assert c.credit == 0
        c.pay(a)
        c.pay(a)
        assert c.credit == 1700
    c.pay(b, now=NEXT_MONTH)
    assert c.credit == 1700
    # The credit is for a time that B pays for too, so it stays.
    c.revert(a, now=NEXT_MONTH)
    assert c.credit == 1700
    c.pay(a, now=NEXT_MONTH)
    assert c.credit == 1700
    books(c)


@pytest.mark.parametrize("void", [False, True])
def test_audit_null(void):
    c = _Company()
    a = c.invoice("A")
    c.pay(a)
    CustomContractInvoice.objects.filter(pk=a.pk).update(audit_log=None)
    c.revert(a)
    if void:
        void_contract_invoice(a)
    assert (c.wallet, c.credit) == (0, 0)
    books(c)


@pytest.mark.parametrize("first", ["A", "B"])
def test_two_wallets(first):
    c = _Company()
    a, b = c.invoice("A"), c.invoice("B", period_start=JAN1)
    managed_credits.grant(
        c.org, 20 * USD, idempotency_key="p", actor=None, note="", bucket=Bucket.PROMO
    )
    c.pay(a)
    c.pay(b)
    c.spend_wallet(220)
    assert c.wallet == 1300
    x, y = (a, b) if first == "A" else (b, a)
    c.revert(x)
    assert c.wallet == 550
    c.revert(y)
    assert c.wallet == 0
    c.pay(y)
    c.pay(x)
    c.pay(x)
    assert c.wallet == 1300
    books(c)


def test_commit_edits():
    c = _Company()
    a = c.invoice("A")
    q = OrganizationBillingContract.objects.filter(pk=c.contract.pk)
    c.pay(a)
    c.spend_wallet(200)
    c.revert(a)
    q.update(included_wallet_commit_usd=100)
    c.pay(a)
    assert c.wallet == 0
    c.revert(a)
    q.update(included_wallet_commit_usd=1000)
    c.pay(a)
    assert c.wallet == 800
    c.spend_wallet(800, seq=2)
    c.revert(a)
    c.pay(a)
    c.pay(a)
    assert c.wallet == 0
    q.update(included_wallet_commit_usd=None)
    c.revert(a)
    c.pay(a)
    assert c.wallet == 0
    books(c)


def test_dispute_open():
    c = _Company()
    a = c.invoice("A")
    c.pay(a)
    with patch.object(
        managed_credits, "freeze_reason_for", return_value="dispute_open"
    ):
        c.revert(a)
        assert c.wallet == 0
        # Nothing is granted while a dispute is open. Staff records the payment later.
        with pytest.raises(managed_credits.ManagedCreditError, match="frozen"):
            c.pay(a)
    a.refresh_from_db()
    assert a.status == "pending_transfer"
    c.pay(a)
    assert (c.wallet, c.credit) == (750, 2000)
    books(c)


def test_refill_from_before_the_change():
    c = _Company()
    a, b = c.invoice("A"), c.invoice("B", period_start=JAN1)
    c.pay(a)
    real = service.refill_monthly_scoped_credits
    with patch.object(
        service,
        "refill_monthly_scoped_credits",
        lambda g, *, actor=None, now=None, paid_invoice=None: real(
            g, actor=actor, now=now
        ),
    ):
        c.pay(b, now=NEXT_MONTH)
    c.revert(b, now=NEXT_MONTH)
    assert c.credit == 0, f"credit {c.credit}"


def test_scoped_shortfall_recorded():
    c = _Company()
    a = c.invoice("A")
    c.pay(a)
    c.spend_credit(500)
    said = c.revert(a)["credits_taken_back"]["scoped_credits"][0]
    assert "shortfall_usd" in said, said


def test_number_edited():
    c = _Company()
    a = c.invoice("A")
    c.pay(a)
    CustomContractInvoice.objects.filter(pk=a.pk).update(invoice_number="A-new")
    c.revert(a)
    w1 = c.wallet
    c.pay(a)
    assert (w1, c.wallet) == (0, 750), f"{w1}, {c.wallet}"


def _run(*jobs):
    out = [None] * len(jobs)

    def go(i, job):
        try:
            out[i] = job()
        except BaseException as e:  # noqa: BLE001
            out[i] = e
        finally:
            connection.close()

    ts = [threading.Thread(target=go, args=(i, j)) for i, j in enumerate(jobs)]
    [t.start() for t in ts]
    [t.join(60) for t in ts]
    return out


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("what", ["revert", "pay"])
def test_deadlock_with_a_tool_call(what):
    from ee.usage.services.tool_credit_settlement import settle_managed_tool_call

    c = _Company()
    a = c.invoice("A")
    if what == "revert":
        c.pay(a)
    else:
        managed_credits.grant(
            c.org, USD, idempotency_key="p", actor=None, note="", bucket=Bucket.PROMO
        )
        ScopedCreditGrant.objects.filter(pk=c.grant.pk).update(remaining_balance_usd=9)
    name = "take_back" if what == "revert" else "grant"
    holds = threading.Event()
    real = getattr(managed_credits, name)

    def slow(*x, **k):
        holds.set()
        time.sleep(1.5)
        return real(*x, **k)

    def tool():
        holds.wait(20)
        return settle_managed_tool_call(
            c.org,
            event_id="ev1",
            app_id="exa",
            tool_name="search",
            credential_type="managed",
            cost_source="price_table",
            reported_upstream_micros=1000,
            reported_billed_micros=1000,
            occurred_at=NOW,
        )

    with patch.object(managed_credits, name, slow):
        out = _run(lambda: getattr(c, what)(_again(a)), tool)
    bad = [
        f"{type(o).__name__}: {str(o)[:60]}"
        for o in out
        if isinstance(o, BaseException)
    ]
    assert not bad, bad


@pytest.mark.django_db(transaction=True)
def test_deadlock_consume_and_revert_two_grants():
    c = _Company()
    ScopedCreditGrant.objects.create(
        organization=c.org,
        contract=c.contract,
        name="Two",
        eligible_categories=["all"],
        monthly_amount_usd=100,
        starts_at=datetime(2026, 12, 1, tzinfo=UTC),
    )
    a = c.invoice("A")
    c.pay(a)
    one, two = ScopedCreditGrant.objects.filter(organization=c.org).order_by("id")
    ScopedCreditGrant.objects.filter(pk=one.pk).update(
        expires_at=datetime(2028, 1, 1, tzinfo=UTC)
    )
    ScopedCreditGrant.objects.filter(pk=two.pk).update(
        expires_at=datetime(2027, 6, 1, tzinfo=UTC)
    )
    held, go = threading.Event(), threading.Event()

    def holder():
        with transaction.atomic():
            ScopedCreditGrant.objects.select_for_update().get(pk=one.pk)
            held.set()
            go.wait(20)

    def revert():
        held.wait(20)
        return c.revert(_again(a))

    def consume():
        held.wait(20)
        time.sleep(1)
        threading.Timer(1, go.set).start()
        return consume_scoped_credits(
            c.org, "gateway_mcp", Decimal(10), idempotency_key="u", now=NOW
        )

    out = _run(holder, revert, consume)
    bad = [
        f"{type(o).__name__}: {str(o)[:60]}"
        for o in out
        if isinstance(o, BaseException)
    ]
    assert not bad, bad


@pytest.mark.django_db(transaction=True)
def test_mixed_storm():
    c = _Company()
    a, b = c.invoice("A"), c.invoice("B", period_start=JAN1)
    c.pay(a)
    c.pay(b)

    def safe(f):
        try:
            return f()
        except ValueError as e:
            return str(e)

    jobs = []
    for inv in (a, b):
        jobs += [lambda i=inv: safe(lambda: c.revert(_again(i)))] * 3
        jobs += [lambda i=inv: safe(lambda: c.pay(_again(i)))] * 3
    jobs += [lambda: refill_due_monthly_scoped_credits(now=NOW)] * 2
    out = _run(*jobs)
    bad = [repr(o)[:100] for o in out if isinstance(o, BaseException)]
    assert not bad, bad
    c.pay(_again(a))
    c.pay(_again(b))
    assert (c.wallet, c.credit) == (1500, 2000)
    books(c)
    c.assert_books_are_right()


DEC14 = datetime(2026, 12, 14, 12, tzinfo=UTC)
DEC20 = datetime(2026, 12, 20, 12, tzinfo=UTC)
JAN5 = datetime(2027, 1, 5, 12, tzinfo=UTC)
JAN9 = datetime(2027, 1, 9, 12, tzinfo=UTC)


def _cadence(c, cadence, **fields):
    ScopedCreditGrant.objects.filter(pk=c.grant.pk).update(
        grant_cadence=cadence, **fields
    )


@pytest.mark.parametrize("cadence", ["monthly", "quarterly", "annual", "one_time"])
@pytest.mark.parametrize("rollover", [False, True])
@pytest.mark.parametrize("period", [None, date(2026, 12, 15), date(2026, 12, 1)])
def test_a_replacement_brings_the_credit_whatever_its_period(cadence, rollover, period):
    c = _Company(rollover=rollover)
    _cadence(c, cadence, total_months=12)
    a = c.invoice("A")
    c.pay(a)
    c.revert(a, now=DEC14)
    void_contract_invoice(a, now=DEC14)

    c.pay(c.invoice("A2", period_start=period), now=DEC20)

    assert (c.wallet, c.credit) == (750, 2000)
    books(c)


@pytest.mark.parametrize("paid_first", [False, True])
def test_a_december_invoice_that_was_paid_late_is_replaced(paid_first):
    c = _Company()
    a, a2 = c.invoice("A"), c.invoice("A2")
    c.pay(a, now=JAN5)
    if paid_first:
        c.pay(a2, now=JAN9)
    c.revert(a, now=JAN9)
    void_contract_invoice(a, now=JAN9)
    if not paid_first:
        c.pay(a2, now=JAN9)

    assert (c.wallet, c.credit) == (750, 2000)


@pytest.mark.parametrize("cadence", ["monthly", "quarterly", "annual"])
@pytest.mark.parametrize("spent", [1999, 2000])
def test_a_bounce_moves_no_refill_date(cadence, spent):
    c = _Company()
    _cadence(c, cadence)
    a = c.invoice("A", period_end=date(2027, 11, 30))
    c.pay(a)
    c.grant.refresh_from_db()
    due, months = c.grant.next_refill_at, c.grant.months_granted
    c.spend_credit(spent)

    c.revert(a, now=DEC14)
    c.pay(a, now=DEC14)

    c.grant.refresh_from_db()
    assert (c.grant.next_refill_at, c.grant.months_granted) == (due, months)
    assert c.credit == 2000 - spent
    refill_due_monthly_scoped_credits(now=JAN5)
    assert c.credit == 2000 - spent


@pytest.mark.parametrize("cadence", ["monthly", "quarterly", "annual", "one_time"])
@pytest.mark.parametrize("rollover", [False, True])
@pytest.mark.parametrize("bounce", ["before B", "after B"])
@pytest.mark.parametrize("again", [False, True])
def test_a_bounce_beside_a_second_invoice(cadence, rollover, bounce, again):
    """Against the same payments without a bounce."""

    def play(bounces):
        c = _Company(rollover=rollover)
        _cadence(c, cadence)
        a = c.invoice(f"A-{bounces}")
        b = c.invoice(f"B-{bounces}", period_start=JAN1)
        c.pay(a)
        c.spend_credit(300, key=f"use-{bounces}")
        if bounces and bounce == "before B":
            c.revert(a, now=DEC14)
        c.pay(b, now=NEXT_MONTH)
        if bounces and bounce == "after B":
            c.revert(a, now=NEXT_MONTH)
        if bounces and again:
            c.pay(a, now=NEXT_MONTH)
        books(c)
        c.grant.refresh_from_db()
        return c.credit, c.grant.next_refill_at

    credit, due = play(False)
    unpaid = 1700 if cadence == "monthly" and rollover and not again else 0

    got = play(True)

    if unpaid and bounce == "after B":
        # The spent 300 are charged to the invoice that went.
        unpaid = 2000
    assert got == (credit - unpaid, due)


def test_a_month_that_nobody_paid_is_not_one_of_the_agreed_months():
    c = _Company()
    _cadence(c, "monthly", total_months=2)
    a = c.invoice("A")
    c.pay(a)
    c.revert(a, now=DEC14)
    void_contract_invoice(a, now=DEC14)
    c.pay(c.invoice("B", period_start=JAN1), now=NEXT_MONTH)
    c.spend_credit(2000, now=NEXT_MONTH)

    c.pay(c.invoice("F", period_start=date(2027, 2, 1)), now=FEB)

    assert c.credit == 2000


def test_a_comped_contract_keeps_its_credit():
    c = _Company(status="active")
    OrganizationBillingContract.objects.filter(pk=c.contract.pk).update(
        payment_rail="comped"
    )
    refill_due_monthly_scoped_credits(now=NOW)
    extra = c.invoice("A")
    c.pay(extra)
    c.revert(extra, now=DEC14)
    void_contract_invoice(extra, now=DEC14)

    assert (c.wallet, c.credit) == (0, 2000)


def test_paid_twice_on_a_contract_that_is_over_is_still_taken_back():
    c = _Company()
    a = c.invoice("A")
    c.pay(a)
    OrganizationBillingContract.objects.filter(pk=c.contract.pk).update(
        status="canceled"
    )
    c.pay(a)

    c.revert(a)

    assert (c.wallet, c.credit) == (0, 0)


def test_a_number_that_is_used_again_is_another_invoice():
    c = _Company()
    a = c.invoice("N1")
    c.pay(a)
    CustomContractInvoice.objects.filter(pk=a.pk).update(invoice_number="N1-old")
    b = c.invoice("N1", period_start=JAN1)
    c.pay(b)
    assert c.wallet == 1500

    c.revert(b)

    assert c.wallet == 750
    books(c)


def test_a_replacement_with_another_period_is_told_and_put_right():
    """Beside a paid invoice nobody knows what the new one replaces. The credit waits,
    finance is told, and the same period start brings it."""
    c = _Company()
    c.pay(c.invoice("A"))
    b = c.invoice("B", period_start=JAN1)
    c.pay(b, now=NEXT_MONTH)
    c.revert(b, now=NEXT_MONTH)
    void_contract_invoice(b, now=NEXT_MONTH)
    b2 = c.invoice("B2", period_start=date(2027, 1, 15))

    assert c.pay(b2, now=NEXT_MONTH)["scoped_credits_still_put_aside_usd"] == "2000.00"
    assert c.credit == 0

    CustomContractInvoice.objects.filter(pk=b2.pk).update(period_start=JAN1)
    assert c.pay(b2, now=NEXT_MONTH)["scoped_credits_still_put_aside_usd"] == "0.00"
    assert (c.wallet, c.credit) == (1500, 2000)
