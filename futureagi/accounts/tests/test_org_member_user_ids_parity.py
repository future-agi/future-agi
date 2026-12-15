"""Parity tests for the shared accounts.services.workspace_members.org_member_user_ids helper."""

from __future__ import annotations

import uuid

import pytest

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import WorkspaceMembership
from accounts.services.workspace_members import (
    org_member_user_ids,
    seats_still_in_organization,
)
from ai_tools.tools.users._membership import org_member_user_ids as ai_tools_helper
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db


def test_ai_tools_shares_accounts_org_member_user_ids_helper():
    """AI tools and accounts must import the exact same org_member_user_ids helper."""
    assert ai_tools_helper is org_member_user_ids


def test_org_member_user_ids_none_has_no_members():
    no_org = User.objects.create_user(
        email=f"no-org-{uuid.uuid4().hex[:8]}@example.com",
        password="testpassword123",
        name="no-org",
        organization=None,
        organization_role=OrganizationRoles.MEMBER,
    )
    OrganizationMembership._base_manager.filter(user=no_org).delete()
    no_org.refresh_from_db()
    assert no_org.organization_id is None
    assert not org_member_user_ids(None).exists()


def test_org_member_user_ids_matches_get_membership_level_and_workspace_seats(
    organization, workspace
):
    other_org = Organization.objects.create(
        name=f"Other Parity Org {uuid.uuid4().hex[:6]}"
    )

    def _make_user(prefix, home_org):
        u = User.objects.create_user(
            email=f"{prefix}-{uuid.uuid4().hex[:8]}@example.com",
            password="testpassword123",
            name=prefix,
            organization=home_org,
            organization_role=OrganizationRoles.MEMBER,
        )
        OrganizationMembership._base_manager.filter(user=u).delete()
        return u

    active_member = _make_user("active", other_org)
    OrganizationMembership.no_workspace_objects.create(
        user=active_member,
        organization=organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )

    inactive_legacy = _make_user("inactive-legacy", organization)
    OrganizationMembership.no_workspace_objects.create(
        user=inactive_legacy,
        organization=organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=False,
    )

    deleted_legacy = _make_user("deleted-legacy", organization)
    OrganizationMembership.no_workspace_objects.create(
        user=deleted_legacy,
        organization=organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
        deleted=True,
    )

    pure_legacy = _make_user("pure-legacy", organization)
    outsider = _make_user("outsider", other_org)

    candidates = [
        active_member,
        inactive_legacy,
        deleted_legacy,
        pure_legacy,
        outsider,
    ]
    ids_by_instance = set(
        org_member_user_ids(organization).values_list("id", flat=True)
    )
    ids_by_pk = set(org_member_user_ids(organization.pk).values_list("id", flat=True))
    assert ids_by_instance == ids_by_pk

    for candidate in candidates:
        expected = candidate.get_membership_level(organization) is not None
        assert (candidate.id in ids_by_instance) is expected

    seats = [
        WorkspaceMembership.no_workspace_objects.create(
            user=candidate,
            workspace=workspace,
            level=Level.MEMBER,
            is_active=True,
        )
        for candidate in candidates
    ]
    kept_user_ids = {
        seat.user_id for seat in seats_still_in_organization(seats, organization)
    }
    expected_kept = {
        candidate.id for candidate in candidates if candidate.id in ids_by_instance
    }
    assert kept_user_ids == expected_kept
