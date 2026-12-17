"""
Pytest configuration for RunPrompt Handler tests.

This conftest.py registers custom markers used throughout the test suite.
"""

import pytest


def pytest_configure(config):
    """Register custom markers."""
    config.addinivalue_line("markers", "unit: Unit tests (no external dependencies)")
    config.addinivalue_line(
        "markers", "integration: Integration tests with mocked APIs"
    )
    config.addinivalue_line(
        "markers", "live: Tests that call live APIs (requires API keys)"
    )


# The custom model handler tests save a CustomAIModel row for a real
# organization, owner and workspace. agentic_eval runs on its own pytest.ini,
# where the backend root conftest (and its organization, user and workspace
# fixtures) is not loaded, so this folder builds the same three rows itself.
# In a backend session that also collects these files, these fixtures stand in
# for the root ones for this folder only, with the same rows and context.


@pytest.fixture
def organization(db):
    """An organization with no other members."""
    from accounts.models.organization import Organization

    return Organization.objects.create(name="Test Organization")


@pytest.fixture
def user(db, organization):
    """The organization's owner, with an active default workspace.

    The owner holds an organization membership and a workspace membership,
    and the workspace context names the owner, the organization and the
    workspace while the test runs. The context is cleared afterwards.
    """
    import uuid

    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User
    from accounts.models.workspace import Workspace, WorkspaceMembership
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles
    from tfc.middleware.workspace_context import (
        clear_workspace_context,
        set_workspace_context,
    )

    clear_workspace_context()
    set_workspace_context(organization=organization)
    owner = User.objects.create_user(
        email=f"test-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Test User",
        organization=organization,
        organization_role=OrganizationRoles.OWNER,
    )
    org_membership, _ = OrganizationMembership.no_workspace_objects.get_or_create(
        user=owner,
        organization=organization,
        defaults={
            "role": OrganizationRoles.OWNER,
            "level": Level.OWNER,
            "is_active": True,
        },
    )
    workspace = Workspace.objects.create(
        name="Test Workspace",
        organization=organization,
        is_default=True,
        is_active=True,
        created_by=owner,
    )
    WorkspaceMembership.no_workspace_objects.get_or_create(
        user=owner,
        workspace=workspace,
        defaults={
            "role": "workspace_admin",
            "level": Level.OWNER,
            "is_active": True,
            "organization_membership": org_membership,
        },
    )
    set_workspace_context(workspace=workspace, organization=organization, user=owner)
    yield owner
    clear_workspace_context()


@pytest.fixture
def workspace(db, user):
    """The owner's default workspace."""
    from accounts.models.workspace import Workspace

    return Workspace.objects.get(organization=user.organization, is_default=True)
