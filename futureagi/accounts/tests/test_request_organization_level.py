"""Authentication stores the organization level next to the workspace.

Read scope for a request with no workspace depends on it
(tfc.utils.workspace_scope).
"""

import uuid
from types import SimpleNamespace

import pytest
from django.test import RequestFactory
from rest_framework.request import Request

from accounts.authentication import APIKeyAuthentication
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context
from tfc.utils.workspace_scope import (
    reads_without_workspace_allowed,
    workspace_reads_closed,
)

pytestmark = pytest.mark.django_db


def _org_only_user(organization, level, role):
    user = User.objects.create_user(
        email=f"level-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="synthetic-pass-123",
        name="level-check",
        organization=organization,
        organization_role=role,
    )
    OrganizationMembership.no_workspace_objects.update_or_create(
        user=user,
        organization=organization,
        defaults={"role": role, "level": level, "is_active": True},
    )
    return user


def _scoped_read(organization, path="/tracer/shared-links/"):
    request = Request(RequestFactory().get(path))
    request.auth_scope = SimpleNamespace(org_id=organization.id)
    return request


@pytest.fixture(autouse=True)
def _clean_context():
    clear_workspace_context()
    yield
    clear_workspace_context()


def test_a_scoped_member_with_no_workspace_reads_nothing(organization):
    user = _org_only_user(organization, Level.MEMBER, OrganizationRoles.MEMBER)
    # Elsewhere this member is refused (test_no_workspace_requests); the
    # account paths still answer and read nothing scoped to a workspace.
    request = _scoped_read(organization, path="/accounts/user-info/")

    APIKeyAuthentication()._set_workspace_context(request, user)

    assert request.workspace is None
    assert request.organization == organization
    assert request.organization_level == Level.MEMBER
    assert not reads_without_workspace_allowed(request)
    assert workspace_reads_closed(request)


def test_a_scoped_admin_with_no_workspace_reads_the_organization(organization):
    user = _org_only_user(organization, Level.ADMIN, OrganizationRoles.ADMIN)
    request = _scoped_read(organization)

    APIKeyAuthentication()._set_workspace_context(request, user)

    assert request.workspace is None
    assert request.organization_level == Level.ADMIN
    assert reads_without_workspace_allowed(request)
    assert not workspace_reads_closed(request)
