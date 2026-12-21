"""DB-backed anti-farming checks for additional organizations.

An existing user who creates another organization gets a Free subscription
row (so upgrade and add-card work) but no signup credit: the wallet starts at
0. The per-user organization cap refuses with 403. Nothing is patched.
"""

from __future__ import annotations

import pytest
from django.core.cache import cache
from django.test import override_settings
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.views.organization_views import CreateAdditionalOrganizationView
from ee.usage.models.usage import OrganizationSubscription
from ee.usage.utils.usage_entries import create_organization_subscription_if_not_exists
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db


def _owner(email):
    org = Organization.objects.create(name=f"Primary {email}")
    user = User.objects.create(
        email=email,
        organization=org,
        organization_role=OrganizationRoles.OWNER.value,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=org,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=True,
    )
    cache.delete(f"org_create_rate:{user.pk}")
    return org, user


def _create_additional_org(user, name):
    request = APIRequestFactory().post(
        "/accounts/organizations/new/",
        {"name": name, "display_name": name},
        format="json",
    )
    force_authenticate(request, user=user)
    return CreateAdditionalOrganizationView.as_view()(request)


def test_additional_org_wallet_starts_at_zero_while_signup_org_gets_credit():
    primary, user = _owner("ome1885-wallet@example.com")
    primary_sub = create_organization_subscription_if_not_exists(primary)
    assert primary_sub.wallet_balance > 0

    response = _create_additional_org(user, "Second Org Wallet Zero")
    assert response.status_code == 201, response.data

    new_org_id = response.data["result"]["organization"]["id"]
    sub = OrganizationSubscription.objects.get(organization_id=new_org_id)
    assert sub.wallet_balance == 0
    assert sub.wallet_refill_amount == primary_sub.wallet_refill_amount


@override_settings(MAX_ORGANIZATIONS_PER_USER=2, ORG_CREATE_RATE_LIMIT_PER_HOUR=0)
def test_additional_org_cap_refuses_with_403():
    _, user = _owner("ome1885-cap@example.com")

    assert _create_additional_org(user, "Cap Org Two").status_code == 201
    response = _create_additional_org(user, "Cap Org Three")
    assert response.status_code == 403
    assert (
        OrganizationMembership.no_workspace_objects.filter(
            user=user, role=OrganizationRoles.OWNER, is_active=True, deleted=False
        ).count()
        == 2
    )
