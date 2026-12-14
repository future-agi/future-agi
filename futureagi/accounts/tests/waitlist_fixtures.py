"""Shared launch-waitlist fixtures. Rows are built directly, not through signup.

Use: ``from accounts.tests.waitlist_fixtures import gated_org, waitlist_on  # noqa: F401``.
Gate tests must authenticate for real (``jwt_client`` or key headers), never with
``force_authenticate``, or the auth class and the gate never run.
"""

from __future__ import annotations

from dataclasses import dataclass
from uuid import uuid4

import pytest
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.models.waitlist import (
    WAITLIST_SETTINGS_CACHE_KEY,
    WaitlistEntry,
    WaitlistSettings,
    WaitlistStatus,
)
from accounts.models.workspace import Workspace
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context

WAITLIST_TEST_PASSWORD = "testpassword123"


@dataclass
class GatedOrg:
    organization: Organization
    user: User
    entry: WaitlistEntry
    system_key: OrgApiKey


def reset_waitlist_settings_cache() -> None:
    """Drop the cached settings row; on_commit never fires inside a test transaction."""
    from django.core.cache import cache

    cache.delete(WAITLIST_SETTINGS_CACHE_KEY)


def make_gated_org(
    *,
    status: str = WaitlistStatus.WAITLISTED,
    work_email: bool = True,
) -> GatedOrg:
    """What a gated self-serve signup leaves: gated org, owner, entry, disabled system key."""
    clear_workspace_context()
    organization = Organization.objects.create(
        name=f"Waitlist org {uuid4().hex[:8]}", waitlist_gated=True
    )
    user = User.objects.create_user(
        email=f"waitlist-{uuid4().hex[:8]}@futureagi.com",
        password=WAITLIST_TEST_PASSWORD,
        name="Waitlist Owner",
        organization=organization,
        organization_role=OrganizationRoles.OWNER,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=organization,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=True,
    )
    entry = WaitlistEntry.objects.create(
        user=user, organization=organization, status=status, work_email=work_email
    )
    system_key = OrgApiKey.no_workspace_objects.create(
        organization=organization, type="system", enabled=False
    )
    return GatedOrg(organization, user, entry, system_key)


def jwt_client(
    user: User,
    organization: Organization,
    workspace: Workspace | None = None,
    password: str = WAITLIST_TEST_PASSWORD,
) -> APIClient:
    """Log in through /accounts/token/ so the real auth class (and the gate) runs."""
    client = APIClient()
    login = client.post(
        "/accounts/token/",
        {"email": user.email, "password": password},
        format="json",
    )
    assert login.status_code == 200, login.data
    headers = {
        "HTTP_AUTHORIZATION": f"Bearer {login.data['access']}",
        "HTTP_X_ORGANIZATION_ID": str(organization.id),
    }
    if workspace is not None:
        headers["HTTP_X_WORKSPACE_ID"] = str(workspace.id)
    client.credentials(**headers)
    return client


@pytest.fixture
def waitlist_on(db, settings):
    """The env switch on, on Cloud, and the runtime switch on (it defaults off)."""
    settings.LAUNCH_WAITLIST_ENABLED = True
    settings.CLOUD_DEPLOYMENT = "US"
    WaitlistSettings.objects.update_or_create(pk=1, defaults={"enabled": True})
    reset_waitlist_settings_cache()
    yield settings
    reset_waitlist_settings_cache()


@pytest.fixture
def gated_org(db, waitlist_on) -> GatedOrg:
    return make_gated_org()
