"""Auto-reload receipts at the ledger's settings and claim boundaries."""

import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from django.db import DatabaseError

from accounts.models import Organization, User
from agentcc.models import AgentccAutoReloadConsent
from agentcc.services.auto_reload_consent import has_current_auto_reload_consent

pytestmark = [pytest.mark.integration, pytest.mark.django_db, pytest.mark.requires_ee]

VERSION = "auto-reload-v1"
METHOD = "pm_synthetic_test"
START = datetime(2026, 10, 28, tzinfo=UTC)


@pytest.fixture
def topup():
    from ee.usage.services import auto_topup

    return auto_topup


@pytest.fixture
def accounts(organization):
    from ee.usage.models.managed_credits import ManagedCreditAccount

    return ManagedCreditAccount.objects.filter(organization=organization)


@pytest.fixture
def receipts(organization):
    return AgentccAutoReloadConsent.objects.filter(organization=organization)


@pytest.fixture
def configure(topup, organization, user):
    def save(**overrides):
        options = {
            "enabled": True,
            "threshold_micros": 10_000_000,
            "amount_micros": 25_000_000,
            "daily_count_cap": 2,
            "daily_amount_cap_micros": 50_000_000,
            "payment_method_id": METHOD,
            "consent_text_version": VERSION,
            "actor": user,
            **overrides,
        }
        return topup.configure_auto_topup(organization, **options)

    return save


@pytest.mark.parametrize("version", [None, "", "old-terms", f" {VERSION} "])
def test_enable_refuses_missing_or_stale_consent(
    topup, configure, accounts, receipts, version
):
    with pytest.raises(topup.AutoTopupError):
        configure(consent_text_version=version)
    assert not accounts.exists()
    assert not receipts.exists()


@pytest.mark.parametrize("actor", ["missing", "unsaved", "inactive"])
def test_direct_settings_call_requires_an_authenticated_actor(
    topup, configure, accounts, receipts, user, actor
):
    if actor == "inactive":
        user.is_active = False
        candidate = user
    else:
        candidate = User() if actor == "unsaved" else None
    with pytest.raises(topup.AutoTopupError, match="authenticated user"):
        configure(actor=candidate)
    assert not accounts.exists()
    assert not receipts.exists()


def test_enable_records_version_server_time_actor_and_accepted_amounts(
    topup, configure, accounts, receipts, organization, user
):
    from ee.usage.models.managed_credits import ManagedCreditEntry

    with patch.object(topup.timezone, "now", return_value=START):
        configure()
    receipt = receipts.get()
    account = accounts.get()
    assert receipt.consent_version == VERSION == account.autoreload_consent_version
    assert receipt.accepted_at == START == account.autoreload_consent_at
    assert receipt.actor_id == receipt.actor_identifier == user.pk
    assert receipt.threshold_micros == account.autoreload_threshold_micros == 10_000_000
    assert receipt.amount_micros == account.autoreload_amount_micros == 25_000_000
    assert receipt.payment_method_id == account.autoreload_payment_method_id == METHOD
    assert not ManagedCreditEntry.objects.filter(organization=organization).exists()


@pytest.mark.parametrize(
    "change", [{}, {"threshold_micros": 12_000_000}, {"amount_micros": 50_000_000}]
)
def test_every_enabled_save_requires_fresh_acknowledgement(
    topup, configure, accounts, receipts, change
):
    configure()
    before = accounts.values().get()
    with pytest.raises(topup.AutoTopupError):
        configure(consent_text_version="", **change)
    assert accounts.values().get() == before
    assert receipts.count() == 1


def test_reconfirmation_keeps_previous_receipt(topup, configure, accounts, receipts):
    with patch.object(topup.timezone, "now", return_value=START):
        configure()
    later = START + timedelta(seconds=1)
    with patch.object(topup.timezone, "now", return_value=later):
        configure(amount_micros=50_000_000)
    rows = receipts.order_by("accepted_at").values_list("accepted_at", "amount_micros")
    assert list(rows) == [(START, 25_000_000), (later, 50_000_000)]
    assert accounts.get().autoreload_consent_at == later


def test_disable_needs_no_consent_and_reenable_cannot_reuse_it(
    topup, configure, accounts, receipts
):
    configure()
    configure(enabled=False, actor=None, consent_text_version="")
    assert not has_current_auto_reload_consent(accounts.get())
    assert receipts.count() == 1
    with pytest.raises(topup.AutoTopupError):
        configure(consent_text_version="")
    assert not accounts.get().autoreload_enabled


def test_receipt_failure_rolls_back_settings(configure, accounts, receipts):
    configure()
    before = accounts.values().get()
    with patch.object(
        AgentccAutoReloadConsent.objects, "create", side_effect=DatabaseError
    ):
        with pytest.raises(DatabaseError):
            configure(amount_micros=50_000_000)
    assert accounts.values().get() == before
    assert receipts.count() == 1


def test_receipt_read_failure_aborts_claim(topup, configure, organization, accounts):
    configure()
    with patch.object(
        AgentccAutoReloadConsent.objects, "filter", side_effect=DatabaseError
    ):
        with pytest.raises(DatabaseError):
            topup.claim_auto_topup(organization)
    account = accounts.get()
    assert (account.autoreload_seq, account.autoreload_in_flight_seq) == (0, None)


@pytest.mark.parametrize(
    "invalid",
    [
        "missing",
        "stale_account",
        "stale_receipt",
        "no_time",
        "different_time",
        "different_amount",
        "different_threshold",
        "different_method",
        "disabled",
        "foreign_org",
        "no_actor",
        "different_actor",
    ],
)
def test_guard_requires_matching_current_receipt(
    topup, configure, organization, accounts, receipts, invalid
):
    account = configure()
    assert has_current_auto_reload_consent(account)
    if invalid == "missing":
        receipts.delete()
    elif invalid == "stale_account":
        accounts.update(autoreload_consent_version="old-terms")
    elif invalid == "stale_receipt":
        receipts.update(consent_version="old-terms")
    elif invalid == "no_time":
        accounts.update(autoreload_consent_at=None)
    elif invalid == "different_time":
        receipts.update(
            accepted_at=account.autoreload_consent_at - timedelta(seconds=1)
        )
    elif invalid == "different_amount":
        accounts.update(autoreload_amount_micros=30_000_000)
    elif invalid == "different_threshold":
        accounts.update(autoreload_threshold_micros=12_000_000)
    elif invalid == "different_method":
        accounts.update(autoreload_payment_method_id="pm_synthetic_changed")
    elif invalid == "disabled":
        accounts.update(autoreload_enabled=False)
    elif invalid == "foreign_org":
        receipts.update(organization=Organization.objects.create(name="Other org"))
    elif invalid == "no_actor":
        receipts.update(actor=None)
    else:
        receipts.update(actor_identifier=uuid.uuid4())
    assert not has_current_auto_reload_consent(accounts.get())
    assert topup.claim_auto_topup(organization) is None
    account.refresh_from_db()
    assert (account.autoreload_seq, account.autoreload_in_flight_seq) == (0, None)


@pytest.mark.parametrize(
    "version,accepted_at",
    [("", None), (VERSION, None), (VERSION, START), ("old", START)],
    ids=["absent", "version_only", "legacy", "stale"],
)
def test_main_claim_without_current_receipt_never_requests_a_charge(
    topup, organization, accounts, version, accepted_at
):
    account = accounts.create(
        organization=organization,
        autoreload_enabled=True,
        autoreload_threshold_micros=10_000_000,
        autoreload_amount_micros=25_000_000,
        autoreload_payment_method_id=METHOD,
        autoreload_daily_count_cap=2,
        autoreload_daily_amount_cap_micros=50_000_000,
        autoreload_consent_version=version,
        autoreload_consent_at=accepted_at,
    )
    assert topup.claim_auto_topup(organization) is None
    account.refresh_from_db()
    assert (account.autoreload_seq, account.autoreload_in_flight_seq) == (0, None)


def test_main_claim_with_current_consent_preserves_charge_path(
    topup, configure, organization
):
    configure()
    claim = topup.claim_auto_topup(organization)
    assert claim is not None
    assert (claim.amount_micros, claim.payment_method_id) == (25_000_000, METHOD)
    assert topup.claim_auto_topup(organization) is None
