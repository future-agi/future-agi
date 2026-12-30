"""Tests for promotional managed-credit expiry service, command, and schedules."""

from __future__ import annotations

import importlib
import io
import json
from datetime import UTC, datetime, timedelta
from datetime import timezone as timezone_of
from decimal import Decimal
from unittest.mock import MagicMock

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings
from django.utils import timezone

from accounts.models.organization import Organization
from ee.usage.models.custom_billing import (
    ScopedCreditGrant,
    ScopedCreditGrantCadenceChoices,
)
from ee.usage.models.managed_credits import ManagedCreditAccount, ManagedCreditEntry
from ee.usage.services import managed_credits as mc
from ee.usage.services import month_settlement
from ee.usage.services.funding import Bucket
from model_hub.apps import OPERATOR_STARTUP_MUTATION_COMMANDS

Kind = ManagedCreditEntry.Kind
# January is closed, and the time in which a close can still take credits is over.
NOW = datetime(2026, 2, 10, 12, 0, tzinfo=UTC)


class _MonthClose:
    """The notes of the Cloud month close (``ee.cloud.billing.open_months``)."""

    ALL_DEVELOPER = "all-developer"

    def __init__(self):
        self.finished = {"2026-02"}
        self.open = []

    def is_finished(self, period):
        return period in self.finished

    def listed(self):
        return list(self.open)


@pytest.fixture(autouse=True)
def month_close(monkeypatch):
    notes = _MonthClose()
    monkeypatch.setattr(month_settlement, "has_ee", lambda _module: True)
    monkeypatch.setattr(month_settlement, "import_module", lambda _name: notes)
    return notes


@pytest.mark.integration
def test_expired_promotional_grant_expires_once_idempotently(organization):
    grant, created = mc.grant(
        organization,
        500_000_000,
        idempotency_key="promo-jan",
        actor=None,
        note="$500 promo grant",
        bucket=Bucket.PROMO,
        expires_at=datetime(2026, 1, 31, 23, 59, 59, tzinfo=UTC),
    )
    assert created is True

    first = mc.expire_promotional_credits(as_of=NOW)
    assert first["expired_grants"] == 1
    assert first["expired_micros"] == 500_000_000
    assert first["orgs_with_expiry"] == 1
    assert first["errors"] == 0

    bal = mc.ledger_balance(organization)
    assert bal.promo_micros == 0
    assert bal.balance_micros == 0
    assert bal.debt_micros == 0

    expiry_entries = list(
        ManagedCreditEntry.objects.filter(organization=organization, kind=Kind.EXPIRY)
    )
    assert len(expiry_entries) == 1
    assert expiry_entries[0].amount_micros == -500_000_000
    assert expiry_entries[0].related_entry_id == grant.pk
    assert f"expiry:{grant.pk}" in expiry_entries[0].idempotency_key

    # Second run is strictly idempotent and expires $0.
    second = mc.expire_promotional_credits(as_of=NOW)
    assert second["expired_grants"] == 0
    assert second["expired_micros"] == 0
    assert (
        ManagedCreditEntry.objects.filter(
            organization=organization, kind=Kind.EXPIRY
        ).count()
        == 1
    )


@pytest.mark.integration
def test_partial_spend_expires_only_remaining_earliest_expiry_first(organization):
    g1, _ = mc.grant(
        organization,
        100_000_000,
        idempotency_key="promo-g1",
        actor=None,
        note="Expiring Jan 31",
        bucket=Bucket.PROMO,
        expires_at=datetime(2026, 1, 31, 23, 59, 59, tzinfo=UTC),
    )
    mc.grant(
        organization,
        200_000_000,
        idempotency_key="promo-g2",
        actor=None,
        note="Expiring Mar 31",
        bucket=Bucket.PROMO,
        expires_at=datetime(2026, 3, 31, 23, 59, 59, tzinfo=UTC),
    )
    mc.grant(
        organization,
        50_000_000,
        idempotency_key="promo-g3",
        actor=None,
        note="Never expires",
        bucket=Bucket.PROMO,
        expires_at=None,
    )

    # Spend $30 from wallet: consumes earliest-expiring grant G1 first ($70 left on G1).
    mc.debit_usage(
        organization,
        dimension="ai_credits",
        product="evals",
        unit="credits",
        quantity=Decimal("30"),
        amount_micros=30_000_000,
        period="2026-01",
        seq=1,
        funding_source=mc.WALLET_FUNDING,
        occurred_at=datetime(2026, 1, 15, 10, 0, tzinfo=UTC),
        price_catalog_version="v1",
    )

    result = mc.expire_promotional_credits_for_org(organization, as_of=NOW)
    assert result["expired_grants"] == 1
    assert result["expired_micros"] == 70_000_000
    assert result["grants"][0]["grant_id"] == str(g1.pk)

    bal = mc.ledger_balance(organization)
    assert bal.promo_micros == 250_000_000  # G2 ($200) + G3 ($50) untouched
    assert bal.debt_micros == 0

    # Re-running expires $0.
    again = mc.expire_promotional_credits_for_org(organization, as_of=NOW)
    assert again["expired_grants"] == 0
    assert again["expired_micros"] == 0


@pytest.mark.integration
def test_unexpired_grants_and_monthly_scoped_credits_untouched(organization):
    mc.grant(
        organization,
        150_000_000,
        idempotency_key="promo-future",
        actor=None,
        note="Still valid",
        bucket=Bucket.PROMO,
        expires_at=NOW + timedelta(days=30),
    )
    mc.grant(
        organization,
        50_000_000,
        idempotency_key="promo-no-expiry",
        actor=None,
        note="No expiry",
        bucket=Bucket.PROMO,
        expires_at=None,
    )
    scoped = ScopedCreditGrant.objects.create(
        organization=organization,
        name="Startup Monthly Credit",
        eligible_categories=["observe", "evaluate"],
        grant_cadence=ScopedCreditGrantCadenceChoices.MONTHLY,
        monthly_amount_usd=Decimal("1000.00"),
        remaining_balance_usd=Decimal("1000.00"),
        active=True,
        starts_at=datetime(2026, 1, 1, 0, 0, tzinfo=UTC),
        expires_at=datetime(2026, 1, 31, 23, 59, 59, tzinfo=UTC),
    )

    result = mc.expire_promotional_credits(as_of=NOW)
    assert result["expired_grants"] == 0
    assert result["expired_micros"] == 0
    assert mc.ledger_balance(organization).promo_micros == 200_000_000

    scoped.refresh_from_db()
    assert scoped.remaining_balance_usd == Decimal("1000.00")
    assert scoped.active is True


@pytest.mark.integration
def test_dry_run_and_management_command_leave_db_untouched_until_live_run(organization):
    other_org = Organization.objects.create(name="Other Promo Org")
    mc.grant(
        organization,
        250_000_000,
        idempotency_key="promo-cmd-1",
        actor=None,
        note="Expired org 1",
        bucket=Bucket.PROMO,
        expires_at=datetime(2026, 1, 20, 0, 0, tzinfo=UTC),
    )
    mc.grant(
        other_org,
        100_000_000,
        idempotency_key="promo-cmd-2",
        actor=None,
        note="Expired org 2",
        bucket=Bucket.PROMO,
        expires_at=datetime(2026, 1, 20, 0, 0, tzinfo=UTC),
    )

    dry_out = io.StringIO()
    call_command(
        "expire_promotional_credits",
        "--dry-run",
        "--as-of",
        NOW.isoformat(),
        "--org-id",
        str(organization.pk),
        "--json",
        stdout=dry_out,
    )
    dry_payload = json.loads(dry_out.getvalue())
    assert dry_payload["dry_run"] is True
    assert dry_payload["expired_grants"] == 1
    assert dry_payload["expired_micros"] == 250_000_000
    assert (
        ManagedCreditAccount.objects.get(organization=organization).promo_balance_micros
        == 250_000_000
    )
    assert not ManagedCreditEntry.objects.filter(kind=Kind.EXPIRY).exists()

    # Live run scoped to organization leaves other_org untouched.
    live_out = io.StringIO()
    call_command(
        "expire_promotional_credits",
        "--as-of",
        NOW.isoformat(),
        "--org-id",
        str(organization.pk),
        "--json",
        stdout=live_out,
    )
    live_payload = json.loads(live_out.getvalue())
    assert live_payload["dry_run"] is False
    assert live_payload["expired_grants"] == 1
    assert live_payload["expired_micros"] == 250_000_000
    assert mc.ledger_balance(organization).promo_micros == 0
    assert mc.ledger_balance(other_org).promo_micros == 100_000_000

    # Re-run live command -> $0 expired.
    rerun_out = io.StringIO()
    call_command(
        "expire_promotional_credits",
        "--as-of",
        NOW.isoformat(),
        "--org-id",
        str(organization.pk),
        "--json",
        stdout=rerun_out,
    )
    rerun_payload = json.loads(rerun_out.getvalue())
    assert rerun_payload["expired_grants"] == 0
    assert rerun_payload["expired_micros"] == 0


@pytest.mark.unit
def test_promotional_credit_expiry_task_and_schedule_registration(monkeypatch):
    from tfc.celery import celery_app
    from tfc.temporal.schedules.billing import (
        BILLING_SCHEDULES,
        expire_promotional_credits_activity,
    )

    task_name = "ee.usage.tasks.promotional_credits.expire_promotional_credits_task"
    tasks_pkg = importlib.import_module("ee.usage.tasks")
    assert hasattr(tasks_pkg, "expire_promotional_credits_task")
    assert task_name in celery_app.tasks

    celery_app.autodiscover_tasks(lambda: ["ee.usage"], force=True)
    beat_entry = celery_app.conf.beat_schedule["expire_promotional_credits"]
    assert beat_entry["task"] == task_name
    assert beat_entry["schedule"] == 86400
    assert beat_entry["task"] in celery_app.tasks

    by_id = {cfg.schedule_id: cfg for cfg in BILLING_SCHEDULES}
    assert "promotional-credit-expiry-daily" in by_id
    assert (
        by_id["promotional-credit-expiry-daily"].activity_name
        == "expire_promotional_credits_activity"
    )
    assert "expire_promotional_credits" in OPERATOR_STARTUP_MUTATION_COMMANDS

    import ee.usage.tasks.promotional_credits as promo_tasks

    expected = {
        "checked_orgs": 2,
        "orgs_with_expiry": 1,
        "expired_grants": 1,
        "expired_micros": 100_000_000,
        "errors": 0,
    }
    monkeypatch.setattr(
        "ee.usage.services.managed_credits.expire_promotional_credits",
        lambda **_kw: expected,
    )
    task = promo_tasks.expire_promotional_credits_task
    assert (task.run() if hasattr(task, "run") else task()) == expected
    assert expire_promotional_credits_activity._original_func() == expected

    with override_settings(PROMOTIONAL_CREDIT_EXPIRY_ENABLED=False):
        skipped = promo_tasks.run_promotional_credit_expiry()
        assert skipped["skipped"] is True
        assert skipped["expired_micros"] == 0


JAN_15 = datetime(2026, 1, 15, 23, 59, 59, tzinfo=UTC)


def _promo(organization, *, expires_at=JAN_15, usd=50):
    entry, _ = mc.grant(
        organization,
        usd * 1_000_000,
        idempotency_key=f"promo-{expires_at.isoformat()}",
        actor=None,
        note="Promo",
        bucket=Bucket.PROMO,
        expires_at=expires_at,
    )
    return entry


def _close_month(organization, *, usd=40, period="2026-01"):
    """The debit that the Cloud month close writes for a month's platform usage."""
    return mc.debit_usage(
        organization,
        dimension="observe_ingest_gb",
        product="observe",
        unit="gb",
        quantity=Decimal(usd),
        amount_micros=usd * 1_000_000,
        period=period,
        seq=int(period.replace("-", "")),
        funding_source=mc.WALLET_FUNDING,
        occurred_at=datetime(2026, 2, 1, 0, 5, tzinfo=UTC),
        price_catalog_version="v1",
        purpose="v2_platform",
    )


@pytest.mark.integration
def test_mid_month_expiry_waits_for_the_close_and_expires_only_the_rest(
    organization, month_close
):
    """$50 until 15 January, $40 used on 10 January: the credit pays the $40."""
    grant = _promo(organization)
    month_close.finished.clear()

    for moment, reason in (
        (datetime(2026, 1, 16, 1, 0, tzinfo=UTC), "month_not_over"),
        (datetime(2026, 1, 31, 23, 59, 59, tzinfo=UTC), "month_not_over"),
        (datetime(2026, 2, 1, 1, 0, tzinfo=UTC), "close_window_open"),
        (datetime(2026, 2, 8, 1, 0, tzinfo=UTC), "close_not_finished"),
    ):
        result = mc.expire_promotional_credits(as_of=moment)
        assert (result["expired_micros"], result["held_grants"]) == (0, 1)
        assert result["details"][0]["held"][0]["reason"] == reason
        assert mc.ledger_balance(organization).promo_micros == 50_000_000

    rows, created = _close_month(organization)
    assert created is True
    assert [row.funded_promo_micros for row in rows] == [-40_000_000]
    month_close.finished.add("2026-02")

    result = mc.expire_promotional_credits(as_of=datetime(2026, 2, 8, 1, 0, tzinfo=UTC))
    assert (result["expired_micros"], result["held_grants"]) == (10_000_000, 0)
    assert result["details"][0]["grants"][0]["grant_id"] == str(grant.pk)

    # Neither a repeated close nor a repeated sweep moves money again.
    assert _close_month(organization)[1] is False
    assert mc.expire_promotional_credits(as_of=NOW)["expired_micros"] == 0
    bal = mc.ledger_balance(organization)
    assert (bal.promo_micros, bal.balance_micros, bal.debt_micros) == (0, 0, 0)


@pytest.mark.integration
def test_grant_ending_with_the_month_survives_a_close_that_is_late(
    organization, month_close
):
    """The close starts at 00:00 and the sweep at 01:00: an organization that is
    not closed by then keeps its credit, however long the retries take."""
    _promo(organization, expires_at=datetime(2026, 1, 31, 23, 59, 59, tzinfo=UTC))
    month_close.open.append({"org_id": str(organization.pk), "period": "2026-02"})

    for day in (1, 8, 20):
        moment = datetime(2026, 2, day, 1, 0, tzinfo=UTC)
        assert mc.expire_promotional_credits(as_of=moment)["expired_micros"] == 0

    _close_month(organization)
    month_close.open.clear()
    result = mc.expire_promotional_credits(as_of=NOW)
    assert result["expired_micros"] == 10_000_000


@pytest.mark.integration
def test_expired_grant_stays_spendable_until_its_month_is_settled(organization):
    """The wallet has one promotional balance, so the gateway's share is not cut
    off at ``expires_at`` either; it ends with the ledger expiry."""
    _promo(organization)
    held = mc.expire_promotional_credits(as_of=datetime(2026, 1, 20, tzinfo=UTC))
    assert held["held_grants"] == 1
    account = ManagedCreditAccount.objects.get(organization=organization)
    assert mc.pushed_value(account).granted_total_micros == 50_000_000

    mc.expire_promotional_credits(as_of=NOW)
    account.refresh_from_db()
    assert mc.pushed_value(account).granted_total_micros == 0


@pytest.mark.integration
def test_a_live_run_cannot_look_ahead(organization):
    ahead = timezone.now() + timedelta(days=60)
    _promo(organization, expires_at=timezone.now() + timedelta(hours=1))
    with pytest.raises(mc.ManagedCreditError, match="future moment"):
        mc.expire_promotional_credits(as_of=ahead)
    with pytest.raises(CommandError, match="future moment"):
        call_command("expire_promotional_credits", "--as-of", ahead.isoformat())
    assert mc.ledger_balance(organization).promo_micros == 50_000_000
    assert mc.expire_promotional_credits(as_of=ahead, dry_run=True)["checked_orgs"] == 1


@pytest.mark.unit
@pytest.mark.parametrize(
    ("expires_at", "month_end"),
    [
        (JAN_15, datetime(2026, 2, 1, tzinfo=UTC)),
        (
            datetime(2026, 1, 31, 23, 59, 59, tzinfo=UTC),
            datetime(2026, 2, 1, tzinfo=UTC),
        ),
        # The end is exclusive: midnight on the 1st covers nothing of February.
        (datetime(2026, 2, 1, tzinfo=UTC), datetime(2026, 2, 1, tzinfo=UTC)),
        (datetime(2026, 2, 1, 0, 0, 1, tzinfo=UTC), datetime(2026, 3, 1, tzinfo=UTC)),
        (datetime(2025, 12, 5, tzinfo=UTC), datetime(2026, 1, 1, tzinfo=UTC)),
        # 1 February in India is still January in UTC, the month of the close.
        (
            datetime(2026, 2, 1, 2, 0, tzinfo=timezone_of(timedelta(hours=5.5))),
            datetime(2026, 2, 1, tzinfo=UTC),
        ),
    ],
)
def test_month_that_a_grant_covers(expires_at, month_end):
    assert month_settlement.month_end_covering(expires_at) == month_end


@pytest.mark.unit
def test_settlement_holds_on_every_doubt(month_close, monkeypatch):
    def reason(day=10, month=2):
        now = datetime(2026, month, day, tzinfo=UTC)
        return month_settlement.unsettled_reason("org-1", JAN_15, now=now)

    assert reason(day=7) == "close_window_open"
    assert reason(day=8) is None

    month_close.open[:] = [{"org_id": "org-2", "period": "2026-02"}]
    assert reason() is None  # another organization
    month_close.open[:] = [{"org_id": "org-1", "period": "2026-03"}]
    assert reason() is None  # a later month
    month_close.open[:] = [{"org_id": "org-1", "period": "2026-01"}]
    assert reason() == "organization_month_open"  # an earlier month
    month_close.open[:] = [{"org_id": "all-developer", "period": "2026-02"}]
    assert reason() == "organization_month_open"

    # The note of the run is lost: held until no close can take credits any more.
    month_close.open.clear()
    month_close.finished.clear()
    assert reason() == "close_not_finished"
    assert reason(day=7, month=3) == "close_not_finished"
    assert reason(day=8, month=3) is None

    monkeypatch.setattr(month_close, "listed", lambda: 1 / 0)
    assert reason() == reason(day=8, month=3) == "close_state_unknown"

    # Cloud without its billing package is a doubt; self-hosted has no close.
    monkeypatch.undo()
    monkeypatch.setattr(month_settlement, "has_ee", lambda _module: False)
    monkeypatch.setattr(month_settlement, "is_cloud_env", lambda: False)
    assert reason() is None
    monkeypatch.setattr(month_settlement, "is_cloud_env", lambda: True)
    monkeypatch.setattr(
        month_settlement, "import_module", MagicMock(side_effect=ImportError)
    )
    assert reason() == "close_state_unknown"
