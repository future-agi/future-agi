"""J11-W2-003: a saved threshold delivers one email per committed crossing."""

from decimal import Decimal

import pytest
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from ee.usage.services import balance_cache
from ee.usage.services import managed_credits as mc
from ee.usage.tests.ledger_support import spend_record
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

save_settings = pytest.importorskip("agentcc.views.managed_credits").save_settings
AUTO_RELOAD_CONSENT_VERSION = pytest.importorskip(
    "agentcc.auto_reload_terms"
).AUTO_RELOAD_CONSENT_VERSION

pytestmark = [pytest.mark.integration, pytest.mark.django_db]
MICROS = 1_000_000


@pytest.fixture(autouse=True)
def isolated_delivery(monkeypatch, settings, mailoutbox):
    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
    settings.APP_BASE_URL = "https://billing.example.test"
    monkeypatch.setattr(mc, "request_push", lambda *args, **kwargs: None)
    monkeypatch.setattr(balance_cache, "write", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        balance_cache.balance_changed, "send_robust", lambda **kwargs: []
    )


def _fund_and_save(org, user, threshold=Decimal("5")):
    mc.grant(
        org, 10 * MICROS, idempotency_key="w2-alert-funding", actor=None, note="test"
    )
    save_settings(
        mc,
        org,
        {"low_balance_threshold_usd": threshold, "auto_reload": {"enabled": False}},
        Decimal("25"),
        True,
        actor=user,
    )


def _spend(org, request_id, amount, capture):
    with capture(execute=True):
        return mc.settle_spend(spend_record(org, request_id, billed=amount))


def _member(
    org,
    tag,
    *,
    level=None,
    role=OrganizationRoles.MEMBER,
    active=True,
    user_active=True,
):
    person = User.objects.create_user(
        email=f"{tag}@example.test",
        name=tag,
        organization=org,
        organization_role=role,
        is_active=user_active,
    )
    OrganizationMembership.no_workspace_objects.update_or_create(
        user=person,
        organization=org,
        defaults={"role": role, "level": level, "is_active": active},
    )
    return person


def test_j11_saved_threshold_emails_only_active_org_billing_admins(
    organization,
    user,
    mailoutbox,
    django_capture_on_commit_callbacks,
):
    admin = _member(organization, "w2-admin", level=Level.ADMIN)
    legacy = _member(organization, "w2-legacy-admin", role=OrganizationRoles.ADMIN)
    _member(organization, "w2-member", level=Level.MEMBER)
    _member(
        organization, "w2-demoted", level=Level.MEMBER, role=OrganizationRoles.ADMIN
    )
    _member(organization, "w2-inactive", level=Level.ADMIN, active=False)
    _member(organization, "w2-inactive-user", level=Level.ADMIN, user_active=False)
    other = Organization.objects.create(name="Other alert organization")
    _member(other, "w2-other-owner", level=Level.OWNER)
    _fund_and_save(organization, user)

    with django_capture_on_commit_callbacks(execute=True):
        mc.settle_spend(
            spend_record(organization, "w2-alert-crossing", billed=6 * MICROS)
        )
        assert mailoutbox == [], "no mail before transaction commit"

    recipients = {address for message in mailoutbox for address in message.to}
    assert recipients == {user.email, admin.email, legacy.email}
    for message in mailoutbox:
        assert "low" in message.subject.lower()
        assert organization.name in message.body
        assert "$4.00" in message.body and "$5.00" in message.body
        assert "https://billing.example.test/dashboard/settings/billing" in message.body


def test_j11_crossing_deduplicates_replays_and_rearms_after_refunding(
    organization,
    user,
    mailoutbox,
    django_capture_on_commit_callbacks,
):
    capture = django_capture_on_commit_callbacks
    _fund_and_save(organization, user)
    _spend(organization, "w2-at-threshold", 5 * MICROS, capture)
    assert mailoutbox == []  # "below", not "at"
    _, created = _spend(organization, "w2-below-threshold", MICROS, capture)
    assert created and len(mailoutbox) == 1
    _, created = _spend(organization, "w2-below-threshold", MICROS, capture)
    assert not created and len(mailoutbox) == 1
    _spend(organization, "w2-still-below", MICROS, capture)
    assert len(mailoutbox) == 1
    with capture(execute=True):
        mc.refund(organization, "w2-at-threshold", reason="test", actor=user)
    assert len(mailoutbox) == 1
    _spend(organization, "w2-second-crossing", 4 * MICROS, capture)
    assert len(mailoutbox) == 2


def test_j11_rolled_back_crossing_never_emails(
    organization,
    user,
    mailoutbox,
    django_capture_on_commit_callbacks,
):
    _fund_and_save(organization, user)
    with django_capture_on_commit_callbacks(execute=True):
        with pytest.raises(RuntimeError, match="rollback"):
            with transaction.atomic():
                mc.settle_spend(
                    spend_record(organization, "w2-rollback", billed=6 * MICROS)
                )
                raise RuntimeError("rollback")
    assert mailoutbox == []
    assert mc.ledger_balance(organization).balance_micros == 10 * MICROS


def _save(org, user, **alert):
    return save_settings(
        mc,
        org,
        {"low_balance_threshold_usd": None, "auto_reload": {"enabled": False}} | alert,
        Decimal("25"),
        True,
        actor=user,
    )


def _grant(org, usd, key="w2-default-grant"):
    mc.grant(org, usd * MICROS, idempotency_key=key, actor=None, note="test")


def _topup(org, usd, pi, *, purpose=mc.TopupPurpose.TOPUP, seq=None):
    return mc.fulfil_topup(
        org,
        payment=mc.TopupPayment(
            source=mc.TopupSource.PAYMENT_INTENT,
            object_id=pi,
            amount_micros=usd * MICROS,
            mode=mc.StripeMode.TEST,
            purpose=purpose,
            auto_topup_seq=seq,
        ),
    )


def _default_micros(org):
    return mc.get_account(org).low_balance_default_micros


def test_default_level_is_a_fifth_of_the_last_grant_without_a_topup(
    organization, user, mailoutbox, django_capture_on_commit_callbacks
):
    capture = django_capture_on_commit_callbacks
    _grant(organization, 100, "w2-first-grant")
    _grant(organization, 10, "w2-last-grant")
    _spend(organization, "w2-at-default", 108 * MICROS, capture)
    assert mailoutbox == []  # $2.00 left is at the level, not below it
    _spend(organization, "w2-below-default", MICROS, capture)
    assert len(mailoutbox) == 1
    body = mailoutbox[0].body
    assert "$2.00" in body and "$1.00" in body
    assert "20% of your last top-up" in body


def test_default_level_follows_the_last_topup_and_ignores_later_grants(
    organization, user, mailoutbox, django_capture_on_commit_callbacks
):
    capture = django_capture_on_commit_callbacks
    _grant(organization, 1000)
    _topup(organization, 50, "pi_w2_first")
    assert _default_micros(organization) == 10 * MICROS
    _topup(organization, 100, "pi_w2_last")
    _grant(organization, 5, "w2-goodwill")
    assert _default_micros(organization) == 20 * MICROS
    _spend(organization, "w2-to-level", 1135 * MICROS, capture)
    assert mailoutbox == []
    _spend(organization, "w2-crossing", MICROS, capture)
    assert len(mailoutbox) == 1 and "$20.00" in mailoutbox[0].body


def test_refund_adjustment_and_reversal_keep_the_default_level(organization, user):
    _topup(organization, 100, "pi_w2_kept")
    mc.settle_spend(spend_record(organization, "w2-refunded", billed=5 * MICROS))
    mc.refund(organization, "w2-refunded", reason="test", actor=user)
    mc.adjust(
        organization, 500 * MICROS, idempotency_key="w2-adj", reason="test", actor=None
    )
    mc.reverse_topup(
        organization,
        refund_id="re_w2_kept",
        payment_intent_id="pi_w2_kept",
        amount_micros=60 * MICROS,
        mode=mc.StripeMode.TEST,
    )
    mc.expire(organization, 10 * MICROS, idempotency_key="w2-expiry")
    assert _default_micros(organization) == 20 * MICROS


@pytest.mark.parametrize("own,spent,mails", [("5", 85, 0), ("5", 96, 1), ("60", 45, 1)])
def test_an_own_level_wins_over_the_default(
    organization,
    user,
    mailoutbox,
    django_capture_on_commit_callbacks,
    own,
    spent,
    mails,
):
    _topup(organization, 100, "pi_w2_own")
    _save(organization, user, low_balance_threshold_usd=Decimal(own))
    _spend(organization, "w2-own", spent * MICROS, django_capture_on_commit_callbacks)
    assert len(mailoutbox) == mails
    for message in mailoutbox:
        assert f"${own}.00" in message.body
        assert "20%" not in message.body


def test_off_sends_nothing_even_below_zero(
    organization, user, mailoutbox, django_capture_on_commit_callbacks
):
    _topup(organization, 100, "pi_w2_off")
    _save(organization, user, low_balance_alert_enabled=False)
    _spend(organization, "w2-off", 101 * MICROS, django_capture_on_commit_callbacks)
    assert mailoutbox == []


def test_default_mail_is_one_per_crossing_and_armed_again_by_a_topup(
    organization, user, mailoutbox, django_capture_on_commit_callbacks
):
    capture = django_capture_on_commit_callbacks
    _topup(organization, 100, "pi_w2_cycle_1")
    _spend(organization, "w2-cross-1", 85 * MICROS, capture)
    _, created = _spend(organization, "w2-cross-1", 85 * MICROS, capture)
    assert not created
    _spend(organization, "w2-still-below", MICROS, capture)
    assert len(mailoutbox) == 1
    with capture(execute=True):
        _topup(organization, 100, "pi_w2_cycle_2")
        _topup(organization, 100, "pi_w2_cycle_2")
    assert len(mailoutbox) == 1
    _spend(organization, "w2-cross-2", 95 * MICROS, capture)
    assert len(mailoutbox) == 2


def test_rolled_back_default_crossing_never_emails(
    organization, user, mailoutbox, django_capture_on_commit_callbacks
):
    _topup(organization, 100, "pi_w2_rollback")
    with django_capture_on_commit_callbacks(execute=True):
        with pytest.raises(RuntimeError, match="rollback"):
            with transaction.atomic():
                mc.settle_spend(spend_record(organization, "w2-rb", billed=90 * MICROS))
                raise RuntimeError("rollback")
    assert mailoutbox == []


def test_one_call_from_above_the_level_to_below_zero_sends_one_mail(
    organization, user, mailoutbox, django_capture_on_commit_callbacks
):
    capture = django_capture_on_commit_callbacks
    _topup(organization, 100, "pi_w2_negative")
    _spend(organization, "w2-negative", 103 * MICROS, capture)
    assert len(mailoutbox) == 1 and "$-3.00" in mailoutbox[0].body
    # A top-up that mostly repays the debt ends below its own level: that is
    # no crossing, so it sends nothing.
    with capture(execute=True):
        _topup(organization, 3, "pi_w2_debt_only")
    assert len(mailoutbox) == 1


@pytest.fixture
def auto_topup_on(organization, user, settings):
    settings.AUTO_RELOAD_AVAILABLE = True

    def enable(**overrides):
        mc.configure_auto_topup(
            organization,
            **{
                "enabled": True,
                "threshold_micros": 5 * MICROS,
                "amount_micros": 50 * MICROS,
                "daily_count_cap": 100,
                "daily_amount_cap_micros": 5000 * MICROS,
                "payment_method_id": "pm_synthetic_test",
                "consent_text_version": AUTO_RELOAD_CONSENT_VERSION,
                "actor": user,
            }
            | overrides,
        )

    return enable


def _auto_cycle(org, n, capture):
    """Spend to $4.00, under the $5.00 trigger, then the automatic charge."""
    spent = mc.ledger_balance(org).balance_micros - 4 * MICROS
    _spend(org, f"w2-auto-{n}", spent, capture)
    return mc.claim_auto_topup(org)


def test_automatic_topup_cycles_send_no_default_mail(
    organization, mailoutbox, django_capture_on_commit_callbacks, auto_topup_on
):
    capture = django_capture_on_commit_callbacks
    _topup(organization, 50, "pi_w2_manual")
    auto_topup_on()
    for n in range(4):
        claim = _auto_cycle(organization, n, capture)
        with capture(execute=True):
            _topup(
                organization,
                50,
                f"pi_w2_auto_{n}",
                purpose=mc.TopupPurpose.AUTO_TOPUP,
                seq=claim.seq,
            )
    assert _default_micros(organization) == 10 * MICROS
    assert mailoutbox == []


def test_an_own_level_still_mails_while_automatic_topup_is_on(
    organization, user, mailoutbox, django_capture_on_commit_callbacks, auto_topup_on
):
    _topup(organization, 50, "pi_w2_manual_own")
    _save(organization, user, low_balance_threshold_usd=Decimal("8"))
    auto_topup_on()
    _auto_cycle(organization, 0, django_capture_on_commit_callbacks)
    assert len(mailoutbox) == 1 and "$8.00" in mailoutbox[0].body


@pytest.mark.parametrize("outcome", ["failed", "requires_action"])
def test_a_failed_automatic_topup_sends_exactly_one_default_mail(
    organization,
    mailoutbox,
    django_capture_on_commit_callbacks,
    auto_topup_on,
    outcome,
):
    capture = django_capture_on_commit_callbacks
    _topup(organization, 50, "pi_w2_manual_fail")
    auto_topup_on()
    claim = _auto_cycle(organization, 0, capture)
    assert mailoutbox == []
    with capture(execute=True):
        mc.finish_auto_topup(organization, seq=claim.seq, outcome=outcome)
        assert mailoutbox == [], "no mail before transaction commit"
    assert len(mailoutbox) == 1
    assert "$4.00" in mailoutbox[0].body and "$10.00" in mailoutbox[0].body
    _spend(organization, "w2-after-failure", MICROS, capture)
    assert len(mailoutbox) == 1


@pytest.mark.parametrize("case", ["off", "own_level", "above_level"])
def test_a_failed_automatic_topup_stays_silent_when_no_default_is_due(
    organization,
    user,
    mailoutbox,
    django_capture_on_commit_callbacks,
    auto_topup_on,
    case,
):
    capture = django_capture_on_commit_callbacks
    _topup(organization, 50, "pi_w2_silent")
    if case == "off":
        _save(organization, user, low_balance_alert_enabled=False)
    if case == "own_level":
        _save(organization, user, low_balance_threshold_usd=Decimal("2"))
    auto_topup_on(threshold_micros=(20 if case == "above_level" else 5) * MICROS)
    _spend(
        organization,
        "w2-silent",
        (35 if case == "above_level" else 46) * MICROS,
        capture,
    )
    claim = mc.claim_auto_topup(organization)
    with capture(execute=True):
        mc.finish_auto_topup(organization, seq=claim.seq, outcome="failed")
    assert mailoutbox == []


@pytest.mark.parametrize(
    "case",
    ["build_runs_none", "no_daily_cap", "no_current_consent", "frozen"],
)
def test_a_saved_automatic_topup_that_never_charges_keeps_the_default_mail(
    organization,
    settings,
    monkeypatch,
    mailoutbox,
    django_capture_on_commit_callbacks,
    auto_topup_on,
    case,
):
    _topup(organization, 50, "pi_w2_never_charges")
    auto_topup_on()
    if case == "build_runs_none":
        settings.AUTO_RELOAD_AVAILABLE = False
    elif case == "no_current_consent":
        mc.ManagedCreditAccount.objects.filter(organization=organization).update(
            autoreload_payment_method_id="pm_w2_changed"
        )
        assert mc.claim_auto_topup(organization) is None
    elif case == "frozen":
        monkeypatch.setattr(
            "ee.usage.services.auto_topup.freeze_reason_for",
            lambda *args, **kwargs: "dispute_open",
        )
    else:
        mc.ManagedCreditAccount.objects.filter(organization=organization).update(
            autoreload_daily_count_cap=None
        )
    _spend(
        organization,
        "w2-never-charges",
        46 * MICROS,
        django_capture_on_commit_callbacks,
    )
    assert len(mailoutbox) == 1


@pytest.mark.parametrize(
    "caps",
    [{"daily_count_cap": 2}, {"daily_amount_cap_micros": 100 * MICROS}],
    ids=["count", "amount"],
)
def test_a_used_up_daily_cap_brings_the_default_mail_back(
    organization, mailoutbox, django_capture_on_commit_callbacks, auto_topup_on, caps
):
    """Two $50 charges fit today: two silent cycles, then no top-up will come."""
    capture = django_capture_on_commit_callbacks
    _topup(organization, 50, "pi_w2_cap_manual")
    auto_topup_on(**caps)
    for n in range(2):
        claim = _auto_cycle(organization, n, capture)
        with capture(execute=True):
            _topup(
                organization,
                50,
                f"pi_w2_cap_{n}",
                purpose=mc.TopupPurpose.AUTO_TOPUP,
                seq=claim.seq,
            )
    assert mailoutbox == []
    assert _auto_cycle(organization, 2, capture) is None
    assert len(mailoutbox) == 1 and "$10.00" in mailoutbox[0].body


def test_a_settled_spend_adds_no_query_for_the_default_level(
    organization, user, django_assert_num_queries, auto_topup_on
):
    """The own-level path is the one every spend already ran."""
    _topup(organization, 100, "pi_w2_queries")
    _save(organization, user, low_balance_threshold_usd=Decimal("1"))
    with CaptureQueriesContext(connection) as own:
        mc.settle_spend(spend_record(organization, "w2-q-own", billed=MICROS))
    _save(organization, user, low_balance_alert_enabled=True)
    with django_assert_num_queries(len(own)):
        mc.settle_spend(spend_record(organization, "w2-q-default", billed=MICROS))
    auto_topup_on()
    with django_assert_num_queries(len(own)):
        mc.settle_spend(spend_record(organization, "w2-q-auto", billed=MICROS))


@pytest.mark.parametrize(
    "start,saved,stored",
    [
        # Today's fields only: a level asks for the mail, null keeps on/off.
        ({}, {"low_balance_threshold_usd": Decimal("7")}, (7 * MICROS, True)),
        ({"low_balance_threshold_usd": Decimal("7")}, {}, (None, True)),
        ({"low_balance_alert_enabled": False}, {}, (None, False)),
        (
            {"low_balance_alert_enabled": False},
            {"low_balance_threshold_usd": Decimal("7")},
            (7 * MICROS, True),
        ),
        # With the new field.
        (
            {"low_balance_threshold_usd": Decimal("7")},
            {"low_balance_alert_enabled": False},
            (None, False),
        ),
        (
            {"low_balance_alert_enabled": False},
            {"low_balance_alert_enabled": True},
            (None, True),
        ),
    ],
)
def test_saved_settings_store_default_own_level_and_off(
    organization, user, start, saved, stored
):
    _save(organization, user, **start)
    account = _save(organization, user, **saved)
    assert (
        account.low_balance_threshold_micros,
        account.low_balance_alert_enabled,
    ) == stored
