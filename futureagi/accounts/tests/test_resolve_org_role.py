"""Tests for accounts.utils.resolve_org_role."""

from datetime import UTC, datetime

import pytest

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.utils import resolve_org_role
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles


def _owner_account(organization, email):
    """An account whose legacy fields say Owner of ``organization``."""
    return User.objects.create_user(
        email=email,
        password="testpassword123",
        name="Legacy Owner",
        organization=organization,
        organization_role=OrganizationRoles.OWNER,
    )


@pytest.mark.unit
class TestResolveOrgRole:
    def test_active_membership_returns_its_role(self, organization):
        account = _owner_account(organization, "role-active@futureagi.com")
        OrganizationMembership.all_objects.create(
            user=account,
            organization=organization,
            role=OrganizationRoles.ADMIN,
            level=Level.ADMIN,
            is_active=True,
        )

        assert resolve_org_role(account, organization) == OrganizationRoles.ADMIN

    def test_account_without_any_row_uses_legacy_role(self, organization):
        account = _owner_account(organization, "role-legacy@futureagi.com")

        assert resolve_org_role(account, organization) == OrganizationRoles.OWNER

    def test_deactivated_membership_gets_no_legacy_fallback(self, organization):
        account = _owner_account(organization, "role-inactive@futureagi.com")
        OrganizationMembership.all_objects.create(
            user=account,
            organization=organization,
            role=OrganizationRoles.OWNER,
            level=Level.OWNER,
            is_active=False,
        )

        assert resolve_org_role(account, organization) is None

    def test_soft_deleted_membership_gets_no_legacy_fallback(self, organization):
        account = _owner_account(organization, "role-deleted@futureagi.com")
        OrganizationMembership.all_objects.create(
            user=account,
            organization=organization,
            role=OrganizationRoles.OWNER,
            level=Level.OWNER,
            is_active=False,
            deleted=True,
            deleted_at=datetime.now(UTC),
        )

        assert resolve_org_role(account, organization) is None
