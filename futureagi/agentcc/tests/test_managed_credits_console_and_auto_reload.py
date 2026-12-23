"""DB and API tests for managed-credits console routes, checkout bindings,
auto-reload arming/events/intents, idempotency, and cross-org isolation."""

from __future__ import annotations

import sys
from decimal import Decimal
from types import ModuleType

import pytest
from django.db import IntegrityError, transaction
from django.test import override_settings
from rest_framework.test import APIClient

from accounts.models import Organization, User
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace
from agentcc.auto_reload_terms import AUTO_RELOAD_CONSENT_VERSION
from agentcc.models import (
    AgentccAutoReloadArming,
    AgentccAutoReloadCreditEvent,
    AgentccAutoReloadIntent,
)
from agentcc.models.auto_reload_consent import AgentccAutoReloadConsent
from agentcc.services import auto_reload_events, checkout_verification
from agentcc.views import managed_credits
from conftest import WorkspaceAwareAPIClient
from ee.usage.models.managed_credits import ManagedCreditAccount
from tfc.constants.levels import Level


def _make_org_user(suffix: str, level: int) -> tuple[Organization, Workspace, User]:
    org = Organization.objects.create(name=f"MC-Org-{suffix}")
    ws = Workspace.objects.create(name=f"MC-WS-{suffix}", organization=org)
    user = User.objects.create_user(
        email=f"mc-{suffix}@example.com", password="TestPassword123!"
    )
    user.organization = org
    user.save(update_fields=["organization"])
    OrganizationMembership.no_workspace_objects.create(
        user=user, organization=org, level=level, is_active=True
    )
    return org, ws, user


def _jwt_client(user: User, org: Organization, ws: Workspace) -> APIClient:
    del org
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    client.set_workspace(ws)
    return client


@pytest.mark.django_db
def test_checkout_binding_idempotency_and_cross_org_isolation():
    org_a, _, user_a = _make_org_user("bind-a", Level.OWNER)
    org_b, _, user_b = _make_org_user("bind-b", Level.OWNER)
    session_id = "cs_test_a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6"

    binding = checkout_verification.record_binding(
        org_a, session_id, Decimal("25.00"), False, user_a
    )
    assert binding.organization_id == org_a.pk
    assert binding.amount_micros == 25_000_000
    assert binding.livemode is False
    assert binding.session_digest != session_id
    assert len(binding.session_digest) == 64

    replay = checkout_verification.record_binding(
        org_a, session_id, Decimal("25.00"), False, user_a
    )
    assert replay.pk == binding.pk

    with pytest.raises(checkout_verification.CheckoutBindingConflict):
        checkout_verification.record_binding(
            org_b, session_id, Decimal("25.00"), False, user_b
        )
    assert checkout_verification.bound_session(org_a, session_id) is not None
    assert checkout_verification.bound_session(org_b, session_id) is None

    with pytest.raises(checkout_verification.CheckoutBindingConflict):
        checkout_verification.record_binding(
            org_a, session_id, Decimal("50.00"), False, user_a
        )


@pytest.mark.django_db
def test_auto_reload_credit_event_idempotency_and_positive_constraint():
    org_a, _, _ = _make_org_user("evt-a", Level.OWNER)
    org_b, _, _ = _make_org_user("evt-b", Level.OWNER)

    ManagedCreditAccount.objects.create(
        organization=org_a,
        autoreload_enabled=True,
        autoreload_threshold_micros=10_000_000,
        autoreload_amount_micros=20_000_000,
    )
    AgentccAutoReloadArming.objects.create(
        organization=org_a, epoch=1, below_threshold=True, intent_id=""
    )

    with transaction.atomic():
        account = ManagedCreditAccount.objects.select_for_update().get(
            organization=org_a
        )
        arming = auto_reload_events.record_locked_auto_reload_credit(
            account,
            ledger_entry_id="entry-1",
            before_micros=5_000_000,
            after_micros=25_000_000,
        )
        assert arming.epoch == 2
        assert arming.below_threshold is False

        # Replaying the exact same ledger_entry_id is idempotent (epoch stays 2)
        arming_replay = auto_reload_events.record_locked_auto_reload_credit(
            account,
            ledger_entry_id="entry-1",
            before_micros=5_000_000,
            after_micros=25_000_000,
        )
        assert arming_replay.epoch == 2

        # Replaying the same ID with different balances fails closed
        with pytest.raises(ValueError, match="differs"):
            auto_reload_events.record_locked_auto_reload_credit(
                account,
                ledger_entry_id="entry-1",
                before_micros=5_000_000,
                after_micros=30_000_000,
            )

    assert AgentccAutoReloadCreditEvent.objects.filter(organization=org_a).count() == 1
    assert AgentccAutoReloadCreditEvent.objects.filter(organization=org_b).count() == 0

    with pytest.raises(IntegrityError):
        with transaction.atomic():
            AgentccAutoReloadCreditEvent.objects.create(
                organization=org_a,
                ledger_entry_id="entry-bad",
                before_micros=10_000_000,
                after_micros=10_000_000,
                threshold_micros=5_000_000,
            )


@pytest.mark.django_db
def test_auto_reload_intent_single_nonterminal_constraint():
    org_a, _, _ = _make_org_user("intent-a", Level.OWNER)
    org_b, _, _ = _make_org_user("intent-b", Level.OWNER)

    intent_a = AgentccAutoReloadIntent.objects.create(
        intent_id="ar-intent-a-1", organization=org_a, epoch=1, state="queued"
    )
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            AgentccAutoReloadIntent.objects.create(
                intent_id="ar-intent-a-2",
                organization=org_a,
                epoch=1,
                state="pending_reconcile",
            )

    AgentccAutoReloadIntent.objects.create(
        intent_id="ar-intent-b-1", organization=org_b, epoch=1, state="queued"
    )

    intent_a.state = "credited"
    intent_a.save(update_fields=["state"])
    AgentccAutoReloadIntent.objects.create(
        intent_id="ar-intent-a-3", organization=org_a, epoch=2, state="queued"
    )
    assert (
        AgentccAutoReloadIntent.objects.filter(
            organization=org_a, state="queued"
        ).count()
        == 1
    )


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, False), ("", False), (" ", False), ("false", False), ("true", True)],
)
def test_auto_reload_is_off_until_an_operator_turns_it_on(monkeypatch, value, expected):
    """Having the Cloud auto top-up runner installed does not start charging
    saved cards."""
    runner = "ee.cloud.billing.managed_auto_topup"
    monkeypatch.setitem(sys.modules, runner, ModuleType(runner))
    if value is None:
        monkeypatch.delenv("BILLING_V2_AUTO_RELOAD_ENABLED", raising=False)
    else:
        monkeypatch.setenv("BILLING_V2_AUTO_RELOAD_ENABLED", value)

    with override_settings(AUTO_RELOAD_AVAILABLE=None):
        assert managed_credits._default_auto_reload_available() is expected


@pytest.mark.django_db
def test_auto_reload_availability_override_and_console_routes():
    org, ws, owner = _make_org_user("console-a", Level.OWNER)
    member = User.objects.create_user(
        email="mc-member-a@example.com", password="TestPassword123!"
    )
    member.organization = org
    member.save(update_fields=["organization"])
    OrganizationMembership.no_workspace_objects.create(
        user=member, organization=org, level=Level.MEMBER, is_active=True
    )

    owner_client = _jwt_client(owner, org, ws)
    member_client = _jwt_client(member, org, ws)

    with override_settings(AUTO_RELOAD_AVAILABLE=False):
        assert managed_credits.is_auto_reload_available() is False
    with override_settings(AUTO_RELOAD_AVAILABLE=True):
        assert managed_credits.is_auto_reload_available() is True

    anon = APIClient()
    assert anon.get("/agentcc/managed-credits/").status_code in (401, 403)
    assert member_client.get("/agentcc/managed-credits/").status_code == 403

    resp = owner_client.get("/agentcc/managed-credits/")
    assert resp.status_code in (200, 503)

    bad_q = owner_client.get("/agentcc/managed-credits/?unexpected=1")
    assert bad_q.status_code == 400

    assert anon.post(
        "/agentcc/managed-credits/auto-reload/trigger/", {}, format="json"
    ).status_code in (401, 403)


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("installed", "key", "refused", "can_buy"),
    [
        (True, "sk_test_x", False, True),
        (True, "sk_test_x", True, False),
        (True, "", False, False),
        (False, "sk_test_x", False, False),
    ],
)
def test_summary_offers_credits_only_where_checkout_would_open(
    monkeypatch, settings, installed, key, refused, can_buy
):
    org, _, _ = _make_org_user("buy-a", Level.OWNER)
    settings.STRIPE_SECRET_KEY = key
    monkeypatch.setattr(managed_credits, "_billing_available", lambda: installed)
    monkeypatch.setattr(checkout_verification, "live_checkout_refused", lambda: refused)
    monkeypatch.setattr(
        managed_credits, "_gateway_account", lambda _org: (None, "unreachable")
    )
    monkeypatch.setattr(managed_credits, "_balance_exhausted", lambda _org: True)

    summary = managed_credits.credit_summary(managed_credits._ledger(), org)

    assert summary["billing_available"] is can_buy
    # The balance stays on the page where credits cannot be bought.
    assert summary["wallet_enabled"] is installed


@pytest.mark.django_db
@override_settings(AUTO_RELOAD_AVAILABLE=True)
def test_enabled_settings_save_stores_account_and_consent_receipt():
    org, _, owner = _make_org_user("save-a", Level.OWNER)
    ManagedCreditAccount.objects.create(
        organization=org, autoreload_payment_method_id="pm_test_save_a"
    )
    data = {
        "low_balance_threshold_usd": Decimal("5.00"),
        "auto_reload": {
            "enabled": True,
            "threshold_usd": Decimal("10.00"),
            "amount_usd": Decimal("25.00"),
            "consent_version": AUTO_RELOAD_CONSENT_VERSION,
        },
    }

    account = managed_credits.save_settings(
        managed_credits._ledger(),
        org,
        data,
        Decimal("10.00"),
        False,
        actor=owner,
    )

    stored = ManagedCreditAccount.objects.get(organization=org)
    assert stored.autoreload_enabled is True
    assert stored.autoreload_consent_version == AUTO_RELOAD_CONSENT_VERSION
    receipt = AgentccAutoReloadConsent.objects.get(organization=org)
    assert receipt.accepted_at == stored.autoreload_consent_at
    assert receipt.actor_id == owner.pk
    assert receipt.amount_micros == 25_000_000
    assert receipt.payment_method_id == "pm_test_save_a"
    assert account.autoreload_enabled is True
