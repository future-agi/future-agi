"""DB and API tests for managed-credits console routes, checkout bindings,
auto-reload arming/events/intents, idempotency, and cross-org isolation."""

from __future__ import annotations

import sys
from decimal import Decimal
from types import ModuleType, SimpleNamespace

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


@override_settings(
    FRONTEND_BASE_URL="https://ui.example.org",
    CORS_ALLOWED_ORIGINS=[],
    CSRF_TRUSTED_ORIGINS=[],
)
def test_checkout_may_return_to_the_ui_address():
    request = SimpleNamespace(get_host=lambda: "api.example.com")
    assert "ui.example.org" in managed_credits._allowed_checkout_redirect_hosts(request)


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


class _NotPossible(ValueError):
    def __init__(self, message, code):
        super().__init__(message)
        self.code = code


def _settings_data(enabled: bool = True, amount: str = "25.00", card: str = "") -> dict:
    auto = {"enabled": enabled, "threshold_usd": None, "amount_usd": None}
    if enabled:
        auto = {
            "enabled": True,
            "threshold_usd": Decimal("10.00"),
            "amount_usd": Decimal(amount),
            "consent_version": AUTO_RELOAD_CONSENT_VERSION,
            "payment_method_id": card,
        }
    return {"low_balance_threshold_usd": None, "auto_reload": auto}


def _save(org, actor, **changes):
    return managed_credits.save_settings(
        managed_credits._ledger(),
        org,
        _settings_data(**changes),
        Decimal("10.00"),
        False,
        actor=actor,
    )


@pytest.fixture
def cloud(monkeypatch, settings):
    """Cloud billing as this service sees it: which card a save agrees to, daily
    limits and the reason a reload that is on charges nothing."""
    settings.AUTO_RELOAD_AVAILABLE = True

    def payment_method(org, shown=""):
        if shown and shown != billing.card:
            raise _NotPossible("Another card is the default now.", "card_changed")
        return billing.card

    billing = SimpleNamespace(
        card="pm_default",
        reason="",
        NotPossible=_NotPossible,
        check_amounts=lambda threshold, amount: None,
        payment_method=payment_method,
        daily_limits=lambda account, amount: (3, 3 * amount),
        refusal=lambda org: billing.reason,
        older_stopped=[],
        stop_older_reload=lambda org: billing.older_stopped.append(org.pk),
    )
    name = "ee.cloud.billing.managed_reload_settings"
    monkeypatch.setitem(sys.modules, name, billing)
    return billing


@pytest.mark.django_db
def test_an_enabled_save_takes_the_default_card_and_daily_limits(cloud):
    org, _, owner = _make_org_user("card-a", Level.OWNER)

    _save(org, owner)

    stored = ManagedCreditAccount.objects.get(organization=org)
    assert stored.autoreload_enabled is True
    assert stored.autoreload_payment_method_id == "pm_default"
    assert stored.autoreload_daily_count_cap == 3
    assert stored.autoreload_daily_amount_cap_micros == 75_000_000
    receipt = AgentccAutoReloadConsent.objects.get(organization=org)
    assert receipt.payment_method_id == "pm_default"


@pytest.mark.django_db
def test_no_save_agrees_to_a_card_that_is_gone(cloud):
    org, _, owner = _make_org_user("card-b", Level.OWNER)
    ManagedCreditAccount.objects.create(
        organization=org, autoreload_payment_method_id="pm_removed"
    )
    cloud.card = None

    with pytest.raises(managed_credits.ManagedCreditsApiError) as refused:
        _save(org, owner)

    assert refused.value.code == "auto_reload_payment_method_required"
    stored = ManagedCreditAccount.objects.get(organization=org)
    assert stored.autoreload_enabled is False
    assert not AgentccAutoReloadConsent.objects.filter(organization=org).exists()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "question", ["check_amounts", "payment_method", "daily_limits"]
)
def test_a_save_cloud_billing_refuses_changes_nothing(cloud, question):
    org, _, owner = _make_org_user("card-c", Level.OWNER)

    def refuse(*_args):
        raise _NotPossible("Choose a lower amount.", "too_much")

    setattr(cloud, question, refuse)
    with pytest.raises(managed_credits.ManagedCreditsApiError) as refused:
        _save(org, owner)

    assert refused.value.status_code == 400
    assert refused.value.code == "too_much"
    assert refused.value.result == "Choose a lower amount."
    assert not ManagedCreditAccount.objects.filter(organization=org).exists()


@pytest.mark.django_db
def test_a_save_agrees_only_to_the_card_that_was_shown(cloud):
    org, _, owner = _make_org_user("card-f", Level.OWNER)
    _save(org, owner, card="pm_default")
    account = managed_credits._ledger().get_account(org)
    shown = managed_credits._settings(account, Decimal("10.00"))["auto_reload"]
    assert shown["payment_method_id"] == "pm_default"
    assert shown["daily_count_cap"] == 3
    assert shown["daily_amount_cap_usd"] == Decimal("75")

    cloud.card = "pm_newer"
    with pytest.raises(managed_credits.ManagedCreditsApiError) as refused:
        _save(org, owner, card="pm_default")
    assert refused.value.code == "card_changed"
    assert (
        ManagedCreditAccount.objects.get(organization=org).autoreload_payment_method_id
        == "pm_default"
    )


@pytest.mark.django_db
def test_a_save_that_names_no_card_never_undoes_another_one(cloud):
    org, _, owner = _make_org_user("card-race", Level.OWNER)
    _save(org, owner)
    accounts = ManagedCreditAccount.objects.filter(organization=org)

    def another_save_meanwhile(_org, shown=""):
        accounts.update(autoreload_payment_method_id="pm_agreed_meanwhile")
        return "pm_default"

    cloud.payment_method = another_save_meanwhile
    with pytest.raises(managed_credits.ManagedCreditsApiError) as refused:
        _save(org, owner)
    assert refused.value.code == "payment_method_changed"
    assert accounts.get().autoreload_payment_method_id == "pm_agreed_meanwhile"
    assert AgentccAutoReloadConsent.objects.filter(organization=org).count() == 1


@pytest.mark.django_db
def test_the_save_takes_the_shown_card_from_the_request(cloud):
    org, ws, owner = _make_org_user("card-g", Level.OWNER)
    client = _jwt_client(owner, org, ws)
    auto = {
        "enabled": True,
        "threshold_usd": 10,
        "amount_usd": 25,
        "consent_version": AUTO_RELOAD_CONSENT_VERSION,
    }

    def put(card):
        body = {
            "low_balance_threshold_usd": None,
            "auto_reload": {**auto, "payment_method_id": card},
        }
        return client.put("/agentcc/managed-credits/settings/", body, format="json")

    refused = put("pm_older")
    assert refused.status_code == 400
    assert refused.data["code"] == "card_changed"

    saved = put("pm_default")
    assert saved.status_code == 200
    answer = saved.data["result"]["auto_reload"]
    assert answer["payment_method_id"] == "pm_default"
    assert answer["daily_count_cap"] == 3


@pytest.mark.django_db
def test_turning_off_keeps_the_amounts_for_the_next_time(cloud):
    org, _, owner = _make_org_user("card-d", Level.OWNER)
    _save(org, owner)

    _save(org, owner, enabled=False)

    stored = ManagedCreditAccount.objects.get(organization=org)
    assert stored.autoreload_enabled is False
    assert stored.autoreload_consent_at is None
    assert stored.autoreload_threshold_micros == 10_000_000
    assert stored.autoreload_amount_micros == 25_000_000

    # Amounts that are sent with "off" are stored, as before.
    managed_credits.save_settings(
        managed_credits._ledger(),
        org,
        {
            "low_balance_threshold_usd": None,
            "auto_reload": {
                "enabled": False,
                "threshold_usd": Decimal("12"),
                "amount_usd": Decimal("40"),
            },
        },
        Decimal("10.00"),
        False,
        actor=owner,
    )
    stored.refresh_from_db()
    assert stored.autoreload_threshold_micros == 12_000_000
    assert stored.autoreload_amount_micros == 40_000_000


@pytest.mark.django_db
def test_on_and_off_replace_the_reload_of_the_older_wallet(cloud):
    org, _, owner = _make_org_user("card-j", Level.OWNER)

    _save(org, owner)
    assert cloud.older_stopped == [org.pk]
    _save(org, owner, enabled=False)
    assert cloud.older_stopped == [org.pk, org.pk]

    # Both are off, or neither when that write fails.
    _save(org, owner)

    def broken(_org):
        raise RuntimeError("the older wallet cannot be written")

    cloud.stop_older_reload = broken
    with pytest.raises(RuntimeError):
        _save(org, owner, enabled=False)
    assert ManagedCreditAccount.objects.get(organization=org).autoreload_enabled is True


@pytest.mark.django_db
def test_a_reason_that_cannot_be_read_does_not_hide_the_settings(cloud):
    org, _, owner = _make_org_user("card-h", Level.OWNER)
    _save(org, owner)

    def broken(_org):
        raise RuntimeError("cloud billing is down")

    cloud.refusal = broken
    account = managed_credits._ledger().get_account(org)
    shown = managed_credits._settings(account, Decimal("10.00"))["auto_reload"]
    assert shown["enabled"] is True
    assert shown["disabled_reason"] == ""


@pytest.mark.django_db
def test_an_older_cloud_billing_is_not_asked(cloud):
    """It has the reason but not yet the card and the limits: the save behaves
    as before, a refusal in words and not an error."""
    org, _, owner = _make_org_user("card-i", Level.OWNER)
    del cloud.stop_older_reload, cloud.payment_method, cloud.daily_limits

    with pytest.raises(managed_credits.ManagedCreditsApiError) as refused:
        _save(org, owner)

    assert refused.value.code == "auto_reload_payment_method_required"


@pytest.mark.django_db
def test_settings_say_why_a_reload_that_is_on_adds_nothing(cloud):
    org, _, owner = _make_org_user("card-e", Level.OWNER)

    def reason():
        account = managed_credits._ledger().get_account(org)
        settings = managed_credits._settings(account, Decimal("10.00"))
        return settings["auto_reload"]["disabled_reason"]

    _save(org, owner)
    assert reason() == ""
    cloud.reason = "consent_actor_not_admin"
    assert reason() == "consent_actor_not_admin"
    _save(org, owner, enabled=False)
    assert reason() == ""


@pytest.mark.django_db
def test_settings_api_carries_default_own_level_and_off():
    org, ws, owner = _make_org_user("low-balance", Level.OWNER)
    client = _jwt_client(owner, org, ws)
    path = "/agentcc/managed-credits/settings/"
    off = {"auto_reload": {"enabled": False}}

    def shown(response):
        assert response.status_code == 200, response.content
        result = response.json()["result"]
        return tuple(
            None if result[name] is None else Decimal(str(result[name]))
            for name in ("low_balance_threshold_usd", "low_balance_default_usd")
        ) + (result["low_balance_alert_enabled"],)

    def put(**body):
        return client.put(path, off | body, format="json")

    assert shown(client.get(path)) == (None, None, True)
    ledger = managed_credits._ledger()
    ledger.grant(org, 40_000_000, idempotency_key="lb", actor=None, note="test")
    assert shown(client.get(path)) == (None, Decimal(8), True)
    assert shown(client.get("/agentcc/managed-credits/")) == (None, Decimal(8), True)

    # Today's fields only.
    assert shown(put(low_balance_threshold_usd=3)) == (Decimal(3), Decimal(8), True)
    assert shown(put(low_balance_threshold_usd=None)) == (None, Decimal(8), True)
    # Off, and an old client's null that must not undo it.
    turned_off = put(low_balance_threshold_usd=None, low_balance_alert_enabled=False)
    assert shown(turned_off) == (None, Decimal(8), False)
    assert shown(put(low_balance_threshold_usd=None)) == (None, Decimal(8), False)
    assert shown(client.get("/agentcc/managed-credits/")) == (None, Decimal(8), False)

    refused = put(low_balance_threshold_usd=3, low_balance_alert_enabled=False)
    assert refused.status_code == 400
    assert shown(client.get(path)) == (None, Decimal(8), False)

    back = put(low_balance_threshold_usd=None, low_balance_alert_enabled=True)
    assert shown(back) == (None, Decimal(8), True)


@pytest.mark.django_db
def test_summary_reflects_current_month_developer_usage(monkeypatch):
    org, _, _ = _make_org_user("month-bal", Level.OWNER)
    ledger = managed_credits._ledger()
    ledger.grant(
        org,
        10_000_000,
        idempotency_key="signup:month-bal",
        actor=None,
        note="test",
    )
    monkeypatch.setattr(
        managed_credits, "_gateway_account", lambda _org: (None, "unreachable")
    )
    monkeypatch.setattr(managed_credits, "_balance_exhausted", lambda _org: False)
    monkeypatch.setattr(
        managed_credits,
        "wallet_after_current_month",
        lambda _org, _micros, *, frozen=False: (0, True),
    )

    summary = managed_credits.credit_summary(ledger, org)

    assert summary["available_usd"] == Decimal("0.000000")
    assert summary["balance_exhausted"] is True
