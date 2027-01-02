"""PG16 integration tests for Simulate RL managed-credit ledger settlement rows."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.utils import timezone

from accounts.models.organization import Organization
from ee.usage.models.managed_credits import ManagedCreditAccount, ManagedCreditEntry
from ee.usage.models.usage import OrganizationSubscription, SubscriptionTier
from ee.usage.services import ledger_reads, managed_credits, money_freeze, reconcile
from simulate.services import harness_usage, rl_ledger, rl_sessions

SCRIPTS_DIR = Path(__file__).resolve().parents[3] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import rl_billing_staging_lane as staging_lane  # noqa: E402

_UNSET = object()


def _make_funded_org(
    grant_micros: int = 25_000_000,
    *,
    billing_path: str = "ledger",
    cutover_at: Any = _UNSET,
    billing_method: str | None = None,
    plan: str = "pro",
) -> Organization:
    org = Organization(name=f"rl-ledger-{uuid4().hex[:8]}")
    org._skip_signup_credit = True
    org.save()
    managed_credits.grant(
        org,
        grant_micros,
        idempotency_key=f"seed-{org.pk}",
        actor=None,
        note="RL ledger test seed",
    )
    effective_cutover = (
        timezone.now() - timedelta(days=365) if cutover_at is _UNSET else cutover_at
    )
    ManagedCreditAccount.objects.filter(organization=org).update(
        billing_path=billing_path,
        cutover_at=effective_cutover,
    )
    if billing_method is not None:
        sub = OrganizationSubscription.objects.filter(
            organization=org, deleted=False
        ).first()
        if sub is not None:
            sub.plan = plan
            sub.billing_method = billing_method
            sub.save(update_fields=["plan", "billing_method"])
        else:
            tier = SubscriptionTier.objects.first()
            if tier is None:
                tier = SubscriptionTier.objects.create(
                    name="enterprise",
                    display_name="Enterprise",
                    monthly_price=0,
                    annual_price=0,
                )
            OrganizationSubscription.objects.create(
                organization=org,
                subscription_tier=tier,
                plan=plan,
                billing_method=billing_method,
            )
    return org


def _per_million_tokens(usd_per_million: str, dimension: str) -> Decimal:
    """A $/1M-token rate expressed per display unit of the loaded billing config.

    rl_ledger divides the native token count by the dimension's
    ``native_to_display_divisor`` before applying the unit price; billing.yaml
    prices tokens per token (divisor 1), and without it rl_ledger falls back to
    a divisor of 1,000,000. Scaling the rate the same way keeps these tests at
    $2.00 per million tokens either way.
    """
    from ee.usage.services.config import BillingConfig

    try:
        divisor = Decimal(
            BillingConfig.get().get_dimension(dimension).native_to_display_divisor
        )
    except Exception:  # noqa: BLE001 - same fallback as rl_ledger without billing.yaml
        divisor = Decimal(1_000_000)
    return Decimal(usd_per_million) * divisor / Decimal(1_000_000)


def _mock_dimension_unit_usd(dimension: str, *, org_id: str | None = None, config=None):
    rates = {
        "sandbox_vcpu_hours": Decimal("0.0014"),
        "sandbox_ram_gib_hours": Decimal("0.0011"),
        "rl_environment_model_usd": Decimal("1.00"),
    }
    if dimension in ("text_sim_tokens", "simulate_text_tokens"):
        return _per_million_tokens("2.00", dimension)
    return rates.get(dimension, Decimal("0"))


def _make_session(
    org: Organization,
    *,
    boot_ts: datetime,
    vcpu: int = 2,
    ram_gib: int = 4,
    test_evaluation_id=None,
):
    return SimpleNamespace(
        id=uuid4(),
        organization_id=org.pk,
        workspace_id=None,
        task="task-1",
        provider_ref=f"sbx-{uuid4().hex[:6]}",
        boot_started_at=boot_ts,
        created_at=boot_ts,
        sandbox_vcpu=vcpu,
        sandbox_ram_gib=ram_gib,
        test_evaluation_id=test_evaluation_id,
    )


@pytest.mark.django_db
def test_rl_sandbox_and_episode_settlement_write_reconciled_ledger_entries(monkeypatch):
    monkeypatch.setattr(rl_sessions, "is_oss", lambda: False)
    monkeypatch.setattr(rl_ledger, "is_oss", lambda: False)
    monkeypatch.setattr(harness_usage, "dimension_unit_usd", _mock_dimension_unit_usd)

    org = _make_funded_org(25_000_000)
    balance_before = Decimal(
        managed_credits.ledger_balance(org).balance_micros
    ) / Decimal(1_000_000)
    started_at = timezone.now() - timedelta(seconds=120)
    deleted_at = started_at + timedelta(seconds=120)
    session = _make_session(org, boot_ts=started_at, vcpu=2, ram_gib=4)

    emitted = []
    with patch("ee.usage.services.emitter.emit", side_effect=emitted.append):
        sbx_count = rl_sessions._emit_rl_sandbox_runtime_events(
            session, deleted_at=deleted_at
        )
        rl_sessions._emit_usage_event(
            session=session,
            record={
                "action": "text_call",
                "amount": 50_000,
                "funding": "platform",
                "outcome": "completed",
                "metering_source": "gateway_metered",
                "gateway_request_count": 2,
                "gateway_total_tokens": 50_000,
            },
        )

    assert sbx_count == 2
    assert len(emitted) == 3

    entries = list(
        ManagedCreditEntry.objects.filter(
            organization=org,
            kind=ManagedCreditEntry.Kind.USAGE_DEBIT,
        ).order_by("dimension")
    )
    assert len(entries) == 3
    by_dim = {e.dimension: e for e in entries}
    assert set(by_dim) == {
        "sandbox_vcpu_seconds",
        "sandbox_ram_gib_seconds",
        "text_sim_tokens",
    }
    # 2 vCPU * 120s = 240 vCPU-s = 240/3600 * $0.0014 = 93 micros (rounded)
    assert by_dim["sandbox_vcpu_seconds"].amount_micros == -93
    assert by_dim["sandbox_vcpu_seconds"].product == "sandboxes"
    assert by_dim["sandbox_vcpu_seconds"].source_kind == "rl_session"
    assert by_dim["sandbox_vcpu_seconds"].source_ref == str(session.id)
    # 4 GiB * 120s = 480 GiB-s = 480/3600 * $0.0011 = 147 micros (rounded)
    assert by_dim["sandbox_ram_gib_seconds"].amount_micros == -147
    assert by_dim["sandbox_ram_gib_seconds"].product == "sandboxes"
    # 50,000 tokens / 1,000,000 * $2.00 = $0.10 = 100,000 micros
    assert by_dim["text_sim_tokens"].amount_micros == -100_000
    assert by_dim["text_sim_tokens"].product == "simulate"
    assert by_dim["text_sim_tokens"].source_ref == str(session.id)

    # Ledger invariants I2 (bucket splits) and I5 (account totals == entries) hold.
    assert reconcile.check_i2(org=org).ok
    assert reconcile.check_i5(org=org).ok

    # Real /usage/ledger/v1/entries/ and /balance/ payload shapes reconcile cleanly
    # through scripts/rl_billing_staging_lane.py with require_ledger_entries=True.
    page = ledger_reads.entries_page(
        org,
        {
            "from": (started_at - timedelta(seconds=5))
            .astimezone(UTC)
            .strftime("%Y-%m-%dT%H:%M:%SZ")
        },
    )
    assert isinstance(page, dict)

    def _fake_opener(req, _timeout):
        return SimpleNamespace(
            status=200, read=lambda: json.dumps(page).encode("utf-8")
        )

    charges = staging_lane.read_session_ledger_entries(
        "https://staging.example.com",
        api_key="k",
        secret_key="s",
        session_id=str(session.id),
        since=started_at - timedelta(seconds=5),
        opener=_fake_opener,
    )
    assert charges.sandbox_entry_count == 2
    assert charges.model_entry_count == 1
    assert charges.sandbox_credits == Decimal("0.000240")
    assert charges.model_credits == Decimal("0.1000")
    assert charges.total_credits == Decimal("0.100240")

    balance_after = Decimal(
        managed_credits.ledger_balance(org).balance_micros
    ) / Decimal(1_000_000)
    delta_check = staging_lane.verify_ledger_delta(
        balance_before,
        balance_after,
        active_sec=Decimal("120"),
        sandbox_rate_per_sec=Decimal("0.00000200"),
        session_id=str(session.id),
        session_charges=charges,
        require_ledger_entries=True,
    )
    assert delta_check.passed is True
    assert Decimal(delta_check.observed_delta) == Decimal("0.100240")
    assert Decimal(delta_check.expected_delta) == Decimal("0.100240")


@pytest.mark.django_db
def test_rl_ledger_settlement_is_idempotent_and_isolated_across_sessions(monkeypatch):
    monkeypatch.setattr(rl_sessions, "is_oss", lambda: False)
    monkeypatch.setattr(rl_ledger, "is_oss", lambda: False)
    monkeypatch.setattr(harness_usage, "dimension_unit_usd", _mock_dimension_unit_usd)

    org = _make_funded_org(10_000_000)
    boot_ts = timezone.now() - timedelta(seconds=60)
    del_ts = boot_ts + timedelta(seconds=60)
    session_a = _make_session(org, boot_ts=boot_ts)
    session_b = _make_session(org, boot_ts=boot_ts)
    episode_record = {"action": "text_call", "amount": 25_000, "funding": "platform"}

    with patch("ee.usage.services.emitter.emit"):
        rl_sessions._emit_rl_sandbox_runtime_events(session_a, deleted_at=del_ts)
        rl_sessions._emit_usage_event(session=session_a, record=episode_record)
        balance_after_first = managed_credits.ledger_balance(org).balance_micros
        count_after_first = ManagedCreditEntry.objects.filter(
            organization=org, kind=ManagedCreditEntry.Kind.USAGE_DEBIT
        ).count()

        # Replaying the exact same session writes zero duplicate rows.
        rl_sessions._emit_rl_sandbox_runtime_events(session_a, deleted_at=del_ts)
        rl_sessions._emit_usage_event(session=session_a, record=episode_record)
        assert managed_credits.ledger_balance(org).balance_micros == balance_after_first
        assert (
            ManagedCreditEntry.objects.filter(
                organization=org, kind=ManagedCreditEntry.Kind.USAGE_DEBIT
            ).count()
            == count_after_first
            == 3
        )

        # A distinct session in the same org & period writes its own 3 rows.
        rl_sessions._emit_rl_sandbox_runtime_events(session_b, deleted_at=del_ts)
        rl_sessions._emit_usage_event(session=session_b, record=episode_record)
        assert (
            ManagedCreditEntry.objects.filter(
                organization=org, kind=ManagedCreditEntry.Kind.USAGE_DEBIT
            ).count()
            == 6
        )
    assert reconcile.check_i2(org=org).ok
    assert reconcile.check_i5(org=org).ok


@pytest.mark.django_db
def test_rl_ledger_settlement_respects_oss_test_eval_and_missing_account_guards(
    monkeypatch,
):
    monkeypatch.setattr(harness_usage, "dimension_unit_usd", _mock_dimension_unit_usd)
    boot_ts = timezone.now() - timedelta(seconds=60)
    del_ts = boot_ts + timedelta(seconds=60)

    # Org with no ManagedCreditAccount writes nothing.
    no_acct_org = Organization(name=f"rl-no-acct-{uuid4().hex[:8]}")
    no_acct_org._skip_signup_credit = True
    no_acct_org.save()
    ManagedCreditAccount.objects.filter(organization=no_acct_org).delete()
    s1 = _make_session(no_acct_org, boot_ts=boot_ts)
    assert (
        rl_ledger.record_rl_sandbox_ledger_debits(
            s1, vcpu_seconds=120.0, ram_gib_seconds=240.0, occurred_at=del_ts
        )
        == []
    )
    assert (
        rl_ledger.record_rl_episode_ledger_debit(
            s1, record={"action": "text_call", "amount": 10_000}, occurred_at=del_ts
        )
        == []
    )

    # Test evaluations never debit the wallet.
    funded_org = _make_funded_org(5_000_000)
    test_session = _make_session(
        funded_org, boot_ts=boot_ts, test_evaluation_id=uuid4()
    )
    assert (
        rl_ledger.record_rl_sandbox_ledger_debits(
            test_session, vcpu_seconds=120.0, ram_gib_seconds=240.0, occurred_at=del_ts
        )
        == []
    )
    assert (
        rl_ledger.record_rl_episode_ledger_debit(
            test_session,
            record={"action": "text_call", "amount": 10_000},
            occurred_at=del_ts,
        )
        == []
    )

    # OSS mode writes nothing.
    monkeypatch.setattr(rl_ledger, "is_oss", lambda: True)
    s2 = _make_session(funded_org, boot_ts=boot_ts)
    assert (
        rl_ledger.record_rl_sandbox_ledger_debits(
            s2, vcpu_seconds=120.0, ram_gib_seconds=240.0, occurred_at=del_ts
        )
        == []
    )
    assert (
        ManagedCreditEntry.objects.filter(
            organization=funded_org, kind=ManagedCreditEntry.Kind.USAGE_DEBIT
        ).count()
        == 0
    )


@pytest.mark.django_db
def test_rl_ledger_settlement_noops_for_legacy_and_pre_cutover_orgs(monkeypatch):
    monkeypatch.setattr(rl_sessions, "is_oss", lambda: False)
    monkeypatch.setattr(rl_ledger, "is_oss", lambda: False)
    monkeypatch.setattr(harness_usage, "dimension_unit_usd", _mock_dimension_unit_usd)

    # 1. Legacy org (billing_path="legacy", cutover_at=None) must NOT be debited.
    legacy_org = _make_funded_org(5_000_000, billing_path="legacy", cutover_at=None)
    boot_ts = timezone.now() - timedelta(seconds=3600)
    del_ts = boot_ts + timedelta(seconds=3600)
    legacy_session = _make_session(legacy_org, boot_ts=boot_ts, vcpu=1, ram_gib=2)

    with patch("ee.usage.services.emitter.emit"):
        rl_sessions._emit_rl_sandbox_runtime_events(legacy_session, deleted_at=del_ts)
        rl_sessions._emit_usage_event(
            session=legacy_session,
            record={"action": "text_call", "amount": 50_000, "funding": "platform"},
        )

    assert (
        ManagedCreditEntry.objects.filter(
            organization=legacy_org, kind=ManagedCreditEntry.Kind.USAGE_DEBIT
        ).count()
        == 0
    )
    assert managed_credits.ledger_balance(legacy_org).balance_micros == 5_000_000

    # 2. Ledger-path org with occurred_at < cutover_at must also no-op.
    future_cutover = del_ts + timedelta(hours=1)
    pre_cutover_org = _make_funded_org(
        5_000_000, billing_path="ledger", cutover_at=future_cutover
    )
    pre_session = _make_session(pre_cutover_org, boot_ts=boot_ts, vcpu=1, ram_gib=2)
    assert (
        rl_ledger.record_rl_sandbox_ledger_debits(
            pre_session, vcpu_seconds=3600.0, ram_gib_seconds=3600.0, occurred_at=del_ts
        )
        == []
    )
    assert (
        rl_ledger.record_rl_episode_ledger_debit(
            pre_session,
            record={"action": "text_call", "amount": 50_000},
            occurred_at=del_ts,
        )
        == []
    )
    assert (
        ManagedCreditEntry.objects.filter(
            organization=pre_cutover_org, kind=ManagedCreditEntry.Kind.USAGE_DEBIT
        ).count()
        == 0
    )
    assert managed_credits.ledger_balance(pre_cutover_org).balance_micros == 5_000_000


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("billing_method", "expected_funding"),
    [
        ("invoice_30", "invoice"),
        ("gcp_marketplace", "marketplace"),
        ("aws_marketplace", "marketplace"),
    ],
)
def test_rl_ledger_settlement_maps_invoice_and_marketplace_channels_without_wallet_debt(
    monkeypatch, billing_method, expected_funding
):
    monkeypatch.setattr(rl_sessions, "is_oss", lambda: False)
    monkeypatch.setattr(rl_ledger, "is_oss", lambda: False)
    monkeypatch.setattr(harness_usage, "dimension_unit_usd", _mock_dimension_unit_usd)

    org = _make_funded_org(
        1_000,
        billing_path="ledger",
        billing_method=billing_method,
        plan="enterprise",
    )
    boot_ts = timezone.now() - timedelta(seconds=3600)
    del_ts = boot_ts + timedelta(seconds=3600)
    session = _make_session(org, boot_ts=boot_ts, vcpu=1, ram_gib=1)

    with patch("ee.usage.services.emitter.emit"):
        rl_sessions._emit_rl_sandbox_runtime_events(session, deleted_at=del_ts)
        rl_sessions._emit_usage_event(
            session=session,
            record={"action": "text_call", "amount": 50_000, "funding": "platform"},
        )

    entries = list(
        ManagedCreditEntry.objects.filter(
            organization=org, kind=ManagedCreditEntry.Kind.USAGE_DEBIT
        ).order_by("dimension")
    )
    assert len(entries) == 3
    assert all(e.funding == expected_funding for e in entries)

    bal = managed_credits.ledger_balance(org)
    assert bal.balance_micros == 1_000
    assert bal.debt_micros == 0
    assert money_freeze.freeze_reason(org) == ""
    assert reconcile.check_i2(org=org).ok
    assert reconcile.check_i5(org=org).ok


@pytest.mark.django_db
def test_rl_ledger_settlement_replay_across_month_boundary_uses_occurred_at(
    monkeypatch,
):
    monkeypatch.setattr(rl_sessions, "is_oss", lambda: False)
    monkeypatch.setattr(rl_ledger, "is_oss", lambda: False)
    monkeypatch.setattr(harness_usage, "dimension_unit_usd", _mock_dimension_unit_usd)

    jan_boot = datetime(2026, 1, 31, 23, 55, 0, tzinfo=UTC)
    jan_end = datetime(2026, 1, 31, 23, 59, 0, tzinfo=UTC)
    feb_replay_now = datetime(2026, 2, 1, 0, 5, 0, tzinfo=UTC)

    org = _make_funded_org(
        10_000_000,
        billing_path="ledger",
        cutover_at=datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC),
    )
    session = _make_session(org, boot_ts=jan_boot, vcpu=2, ram_gib=4)
    session.sandbox_deleted_at = jan_end
    session.ended_at = jan_end
    episode_record = {"action": "text_call", "amount": 25_000, "funding": "platform"}

    with patch("ee.usage.services.emitter.emit"):
        monkeypatch.setattr(timezone, "now", lambda: jan_end)
        rl_sessions._emit_rl_sandbox_runtime_events(session)
        rl_sessions._emit_usage_event(session=session, record=episode_record)
        balance_jan = managed_credits.ledger_balance(org).balance_micros

        # Replay after UTC month rollover: must stay in period 2026-01 with 0 duplicates.
        monkeypatch.setattr(timezone, "now", lambda: feb_replay_now)
        rl_sessions._emit_rl_sandbox_runtime_events(session)
        rl_sessions._emit_usage_event(session=session, record=episode_record)

    entries = list(
        ManagedCreditEntry.objects.filter(
            organization=org, kind=ManagedCreditEntry.Kind.USAGE_DEBIT
        ).order_by("dimension")
    )
    assert len(entries) == 3
    assert all(e.period == "2026-01" for e in entries)
    assert managed_credits.ledger_balance(org).balance_micros == balance_jan
    assert reconcile.check_i2(org=org).ok
    assert reconcile.check_i5(org=org).ok


@pytest.mark.django_db
def test_ac3_documented_fixture_ledger_path_passes_and_legacy_org_is_explained(
    monkeypatch,
):
    """AC3 proof: documented ledger-path fixture reconciles via /balance/ + /entries/;
    legacy orgs intentionally emit 0 ledger debits and fail fast on validate_ledger_path_org.
    """
    monkeypatch.setattr(rl_sessions, "is_oss", lambda: False)
    monkeypatch.setattr(rl_ledger, "is_oss", lambda: False)
    monkeypatch.setattr(harness_usage, "dimension_unit_usd", _mock_dimension_unit_usd)

    now = timezone.now()
    cutover_at = now - timedelta(minutes=5)

    # 1. Legacy org (default billing_path="legacy", cutover_at=None) emits 0 ledger debits
    #    by design and is caught up front by validate_ledger_path_org with the double-billing reason.
    legacy_org = _make_funded_org(25_000_000, billing_path="legacy", cutover_at=None)
    legacy_bal_payload = ledger_reads.balance_payload(legacy_org, now=now)
    legacy_snap = staging_lane.read_ledger_balance_snapshot(
        "https://staging.example.com",
        api_key="k",
        secret_key="s",
        org_label="funded",
        opener=lambda _req, _t: SimpleNamespace(
            status=200, read=lambda: json.dumps(legacy_bal_payload).encode("utf-8")
        ),
    )
    assert legacy_snap.billing_path == "legacy"
    assert legacy_snap.cutover_at is None
    with pytest.raises(staging_lane.StagingLaneError, match="never double-billed"):
        staging_lane.validate_ledger_path_org(legacy_snap, at=now, org_label="funded")

    # 2. Ledger-path fixture org (billing_path="ledger", past cutover_at) passes
    #    validate_ledger_path_org, writes 3 usage_debit rows, and reconciles cleanly.
    funded_org = _make_funded_org(
        25_000_000, billing_path="ledger", cutover_at=cutover_at
    )
    before_payload = ledger_reads.balance_payload(funded_org, now=now)
    before_snap = staging_lane.read_ledger_balance_snapshot(
        "https://staging.example.com",
        api_key="k",
        secret_key="s",
        org_label="funded",
        opener=lambda _req, _t: SimpleNamespace(
            status=200, read=lambda: json.dumps(before_payload).encode("utf-8")
        ),
    )
    staging_lane.validate_ledger_path_org(before_snap, at=now, org_label="funded")
    assert before_snap.billing_path == "ledger"
    assert before_snap.cutover_at is not None and before_snap.cutover_at <= now

    started_at = now - timedelta(seconds=60)
    deleted_at = now
    session = _make_session(funded_org, boot_ts=started_at, vcpu=2, ram_gib=4)
    with patch("ee.usage.services.emitter.emit"):
        rl_sessions._emit_rl_sandbox_runtime_events(session, deleted_at=deleted_at)
        rl_sessions._emit_usage_event(
            session=session,
            record={"action": "text_call", "amount": 50_000, "funding": "platform"},
        )

    after_payload = ledger_reads.balance_payload(funded_org, now=now)
    after_snap = staging_lane.read_ledger_balance_snapshot(
        "https://staging.example.com",
        api_key="k",
        secret_key="s",
        org_label="funded",
        opener=lambda _req, _t: SimpleNamespace(
            status=200, read=lambda: json.dumps(after_payload).encode("utf-8")
        ),
    )
    entries_page = ledger_reads.entries_page(
        funded_org,
        {
            "from": (started_at - timedelta(seconds=5))
            .astimezone(UTC)
            .strftime("%Y-%m-%dT%H:%M:%SZ")
        },
    )
    assert isinstance(entries_page, dict)
    charges = staging_lane.read_session_ledger_entries(
        "https://staging.example.com",
        api_key="k",
        secret_key="s",
        session_id=str(session.id),
        since=started_at - timedelta(seconds=5),
        opener=lambda _req, _t: SimpleNamespace(
            status=200, read=lambda: json.dumps(entries_page).encode("utf-8")
        ),
    )
    check = staging_lane.verify_ledger_delta(
        before_snap.balance_credits,
        after_snap.balance_credits,
        active_sec=Decimal("60"),
        sandbox_rate_per_sec=Decimal("0.00000200"),
        session_id=str(session.id),
        session_charges=charges,
        require_ledger_entries=True,
        billing_path=before_snap.billing_path,
        cutover_at=before_payload["cutover_at"],
    )
    assert check.passed is True
    assert check.billing_path == "ledger"
    assert check.ledger_entry_count == 3
    assert reconcile.check_i2(org=funded_org).ok
    assert reconcile.check_i5(org=funded_org).ok
