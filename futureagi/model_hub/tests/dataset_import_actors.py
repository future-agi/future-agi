"""Two tenants that sign in the way the app does, for the dataset import tests."""

import uuid

from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)

PASSWORD = "import-test-password"


def tenant(label):
    """A new organization with its own owner and default workspace."""
    clear_workspace_context()
    org = Organization.objects.create(name=f"Import Org {label}")
    set_workspace_context(organization=org)
    user = User.objects.create_user(
        email=f"import-{label}-{uuid.uuid4().hex[:8]}@futureagi.com",
        password=PASSWORD,
        name=f"Import {label}",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.get_or_create(
        user=user,
        organization=org,
        defaults={
            "role": OrganizationRoles.OWNER,
            "level": Level.OWNER,
            "is_active": True,
        },
    )
    workspace = Workspace.objects.create(
        name=f"Import Workspace {label}",
        organization=org,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    WorkspaceMembership.no_workspace_objects.get_or_create(
        user=user,
        workspace=workspace,
        defaults={
            "role": "workspace_admin",
            "level": Level.OWNER,
            "is_active": True,
            "organization_membership": membership,
        },
    )
    clear_workspace_context()
    return {"org": org, "user": user, "workspace": workspace}


def login_client(actor):
    """A client with an application-issued token and the real workspace guard."""
    client = APIClient(HTTP_HOST="localhost")
    login = client.post(
        "/accounts/token/",
        {"email": actor["user"].email, "password": PASSWORD},
        format="json",
    )
    assert login.status_code == 200, login.content
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {login.data['access']}",
        HTTP_X_ORGANIZATION_ID=str(actor["org"].id),
        HTTP_X_WORKSPACE_ID=str(actor["workspace"].id),
    )
    return client
