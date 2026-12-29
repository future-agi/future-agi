"""Regression tests tying restricted shared-link creator access to live org membership."""

from types import SimpleNamespace

import pytest

from accounts.models import Organization, User
from accounts.models.organization_membership import OrganizationMembership
from tracer.models.shared_link import (
    AccessType,
    ResourceType,
    SharedLink,
    SharedLinkAccess,
)
from tracer.views.shared_link import _check_shared_link_access

pytestmark = pytest.mark.django_db


def _make_restricted_link(creator, organization):
    return SharedLink.objects.create(
        organization=organization,
        resource_type=ResourceType.TRACE,
        resource_id="trace-123",
        access_type=AccessType.RESTRICTED,
        created_by=creator,
    )


def _req(user):
    return SimpleNamespace(user=user)


def test_restricted_link_creator_allowed_while_active_org_member(user):
    OrganizationMembership.no_workspace_objects.get_or_create(
        user=user,
        organization=user.organization,
        defaults={"is_active": True, "deleted": False},
    )
    link = _make_restricted_link(user, user.organization)

    resolved, error_response = _check_shared_link_access(_req(user), link.token)

    assert error_response is None
    assert resolved.id == link.id


def test_restricted_link_creator_denied_after_membership_removed(user):
    membership, _ = OrganizationMembership.no_workspace_objects.get_or_create(
        user=user,
        organization=user.organization,
        defaults={"is_active": True, "deleted": False},
    )
    link = _make_restricted_link(user, user.organization)

    # Remove creator from the organization (soft-delete + deactivate membership)
    membership.is_active = False
    membership.deleted = True
    membership.save(update_fields=["is_active", "deleted"])

    resolved, error_response = _check_shared_link_access(_req(user), link.token)

    assert resolved is None
    assert error_response is not None
    assert error_response.status_code == 403


def test_restricted_link_creator_denied_when_only_member_of_different_org(user):
    other_org = Organization.objects.create(name="Other Org For Shared Link")
    OrganizationMembership.no_workspace_objects.filter(
        user=user, organization=user.organization
    ).delete()
    OrganizationMembership.no_workspace_objects.create(
        user=user, organization=other_org, is_active=True, deleted=False
    )
    link = _make_restricted_link(user, user.organization)

    resolved, error_response = _check_shared_link_access(_req(user), link.token)

    assert resolved is None
    assert error_response is not None
    assert error_response.status_code == 403


def test_restricted_link_creator_denied_when_deactivated(user):
    OrganizationMembership.no_workspace_objects.get_or_create(
        user=user,
        organization=user.organization,
        defaults={"is_active": True, "deleted": False},
    )
    link = _make_restricted_link(user, user.organization)

    User.objects.filter(pk=user.pk).update(is_active=False)
    user.refresh_from_db()

    resolved, error_response = _check_shared_link_access(_req(user), link.token)

    assert resolved is None
    assert error_response is not None
    assert error_response.status_code == 403


def test_restricted_link_explicit_acl_still_grants_access(user):
    link = _make_restricted_link(user, user.organization)
    OrganizationMembership.no_workspace_objects.filter(
        user=user, organization=user.organization
    ).update(is_active=False, deleted=True)
    SharedLinkAccess.objects.create(shared_link=link, email=user.email, granted_by=user)

    resolved, error_response = _check_shared_link_access(_req(user), link.token)

    assert error_response is None
    assert resolved.id == link.id
