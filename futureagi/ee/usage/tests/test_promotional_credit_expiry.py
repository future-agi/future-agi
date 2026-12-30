"""Tests for promotional managed-credit expiry service, command, and schedules."""

from __future__ import annotations

import importlib
import io
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from django.core.management import call_command
from django.test import override_settings

from accounts.models.organization import Organization
from ee.usage.models.custom_billing import (
    ScopedCreditGrant,
    ScopedCreditGrantCadenceChoices,
)
from ee.usage.models.managed_credits import ManagedCreditAccount, ManagedCreditEntry
from ee.usage.services import managed_credits as mc
from ee.usage.services.funding import Bucket
from model_hub.apps import OPERATOR_STARTUP_MUTATION_COMMANDS

Kind = ManagedCreditEntry.Kind
NOW = datetime(2026, 2, 1, 12, 0, tzinfo=UTC)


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
