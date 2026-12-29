# ruff: noqa: F811 -- shared waitlist fixtures
"""User-info for a gated owner whose membership was deactivated (org-less).

The waitlist is per org: with no active org the user is in the requires_org_setup
flow and user-info carries no waitlist state, even though the legacy
``user.organization`` FK still points at the gated org.
"""

from __future__ import annotations

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.waitlist import WaitlistStatus
from accounts.tests.waitlist_fixtures import (  # noqa: F401
    WAITLIST_TEST_PASSWORD,
    GatedOrg,
    make_gated_org,
    reset_waitlist_settings_cache,
    waitlist_on,
)

pytestmark = pytest.mark.django_db


def _org_less(status: str, profiled: bool) -> GatedOrg:
    gated = make_gated_org(status=status)
    gated.user.role = "ML Engineer"
    gated.user.goals = ["Evaluations"]
    gated.user.save(update_fields=["role", "goals"])
    if profiled:
        gated.entry.profiled_at = timezone.now()
        gated.entry.save(update_fields=["profiled_at"])
    updated = OrganizationMembership.no_workspace_objects.filter(
        user=gated.user, organization=gated.organization
    ).update(is_active=False)
    assert updated == 1
    return gated


def _user_info(gated: GatedOrg, org_header: bool = False) -> dict:
    client = APIClient()
    login = client.post(
        "/accounts/token/",
        {"email": gated.user.email, "password": WAITLIST_TEST_PASSWORD},
        format="json",
    )
    assert login.status_code == 200, login.data
    headers = {"HTTP_AUTHORIZATION": f"Bearer {login.data['access']}"}
    if org_header:
        headers["HTTP_X_ORGANIZATION_ID"] = str(gated.organization.id)
    client.credentials(**headers)
    response = client.get("/accounts/user-info/")
    assert response.status_code == 200, response.data
    return response.data


@pytest.mark.parametrize(
    "status", [WaitlistStatus.WAITLISTED, WaitlistStatus.PRIORITY_REVIEW]
)
@pytest.mark.parametrize("profiled", [False, True])
def test_org_less_gated_owner_has_no_waitlist_state(waitlist_on, status, profiled):
    gated = _org_less(status, profiled)
    data = _user_info(gated)
    assert data["requires_org_setup"] is True
    assert data["waitlist_status"] is None
    assert data["org_setup_pending"] is None
    assert data["profiling_step"] == "done"
    assert "waitlist_gated" not in str(data)


def test_org_less_with_the_gated_org_header_has_no_waitlist_state(waitlist_on):
    gated = _org_less(WaitlistStatus.WAITLISTED, profiled=False)
    data = _user_info(gated, org_header=True)
    assert data["requires_org_setup"] is True
    assert data["waitlist_status"] is None
    assert data["org_setup_pending"] is None
    assert data["profiling_step"] != "building"


def test_org_less_switch_off_matches_switch_on_shape(db, settings):
    settings.LAUNCH_WAITLIST_ENABLED = False
    reset_waitlist_settings_cache()
    gated = _org_less(WaitlistStatus.WAITLISTED, profiled=False)
    data = _user_info(gated)
    assert data["requires_org_setup"] is True
    assert data["waitlist_status"] is None
    assert data["org_setup_pending"] is None
    assert data["profiling_step"] == "done"
