"""Which receipts are visible as current for a saved auto-reload preference."""

import uuid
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


def _person(organization, role, level):
    from accounts.models import User
    from accounts.models.organization_membership import OrganizationMembership

    person = User.objects.create_user(
        email=f"consent-{uuid.uuid4().hex[:8]}@futureagi.com",
        password=uuid.uuid4().hex,
        name="Consent",
        organization=organization,
        organization_role=role,
    )
    OrganizationMembership.no_workspace_objects.get_or_create(
        user=person,
        organization=organization,
        defaults={"role": role, "level": level, "is_active": True},
    )
    return person


@pytest.mark.parametrize("who", ["member", "viewer", "other_org_owner"])
def test_only_an_organization_admin_can_accept_the_terms(account, organization, who):
    from accounts.models import Organization
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    if who == "member":
        person = _person(organization, OrganizationRoles.MEMBER, Level.MEMBER)
    elif who == "viewer":
        person = _person(
            organization, OrganizationRoles.MEMBER_VIEW_ONLY, Level.VIEWER
        )
    else:
        other = Organization.objects.create(name="Another organization")
        person = _person(other, OrganizationRoles.OWNER, Level.OWNER)
    with pytest.raises(AutoReloadConsentError) as error:
        record(account, person)
    assert error.value.code == "auto_reload_consent_admin_required"
    assert not AgentccAutoReloadConsent.objects.filter(
        organization_id=account.organization_id
    ).exists()


def test_an_organization_admin_can_accept_the_terms(account, organization):
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    admin = _person(organization, OrganizationRoles.ADMIN, Level.ADMIN)
    receipt = record(account, admin)
    assert receipt.actor_id == admin.pk
    assert get_current_auto_reload_consent(account) == receipt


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
