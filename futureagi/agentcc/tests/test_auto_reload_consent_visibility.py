"""Which receipts are visible as current for a saved auto-reload preference."""

from types import SimpleNamespace

import pytest
from django.utils import timezone

from agentcc.auto_reload_terms import (
    AUTO_RELOAD_CONSENT_VERSION,
    AutoReloadConsentError,
)
from agentcc.models import AgentccAutoReloadConsent
from agentcc.services.auto_reload_consent import (
    get_current_auto_reload_consent,
    record_auto_reload_consent,
)

pytestmark = [pytest.mark.integration, pytest.mark.django_db]


@pytest.fixture
def account(organization):
    return SimpleNamespace(
        organization_id=organization.pk,
        autoreload_enabled=True,
        autoreload_consent_version=AUTO_RELOAD_CONSENT_VERSION,
        autoreload_consent_at=timezone.now(),
        autoreload_threshold_micros=10_000_000,
        autoreload_amount_micros=25_000_000,
        autoreload_payment_method_id="pm_synthetic_test",
    )


def record(account, user):
    return record_auto_reload_consent(
        account,
        version=AUTO_RELOAD_CONSENT_VERSION,
        actor=user,
        accepted_at=account.autoreload_consent_at,
    )


@pytest.mark.django_db(transaction=True)
def test_receipt_requires_the_settings_transaction(account, user):
    with pytest.raises(RuntimeError, match="settings transaction"):
        record(account, user)


def test_receipt_must_match_the_saved_acknowledgement(account, user):
    account.autoreload_consent_version = "old-terms"
    with pytest.raises(AutoReloadConsentError) as error:
        record(account, user)
    assert error.value.code == "auto_reload_consent_mismatch"


@pytest.mark.parametrize("invalid", ["legacy", "changed_method", "absent"])
def test_enabled_but_unbound_preference_has_no_current_receipt(account, user, invalid):
    if invalid != "absent":
        receipt = record(account, user)
        if invalid == "legacy":
            AgentccAutoReloadConsent.objects.filter(pk=receipt.pk).update(
                payment_method_id=""
            )
        else:
            account.autoreload_payment_method_id = "pm_synthetic_changed"
    assert get_current_auto_reload_consent(account) is None
    assert account.autoreload_enabled


def test_matching_current_consent_is_visible(account, user):
    receipt = record(account, user)
    assert get_current_auto_reload_consent(account) == receipt


def test_disabled_preference_has_no_current_receipt(account, user):
    receipt = record(account, user)
    account.autoreload_enabled = False
    assert get_current_auto_reload_consent(account) is None
    assert AgentccAutoReloadConsent.objects.filter(pk=receipt.pk).exists()


@pytest.mark.parametrize("method", [None, "", " ", " pm_card", "pm_card ", "x" * 256])
def test_invalid_method_cannot_authorize_auto_reload(account, user, method):
    account.autoreload_payment_method_id = method
    with pytest.raises(AutoReloadConsentError) as error:
        record(account, user)
    assert error.value.code == "auto_reload_payment_method_required"
    assert get_current_auto_reload_consent(account) is None
    assert not AgentccAutoReloadConsent.objects.filter(
        organization_id=account.organization_id
    ).exists()
