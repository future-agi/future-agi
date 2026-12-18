"""Shared org/member client fixtures for MCP approval and SIEM tests."""

import json
import uuid
from pathlib import Path

from accounts.models import Organization, User
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from conftest import WorkspaceAwareAPIClient
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

EXAMPLES_DIR = (
    Path(__file__).resolve().parents[3] / "api_contracts" / "gateway" / "examples"
)


def _org_with_owner(name):
    """Another org with its own owner and default workspace."""
    org = Organization.objects.create(name=name)
    owner = User.objects.create_user(
        email=f"m14-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="M14 Other Owner",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=owner,
        organization=org,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=True,
    )
    Workspace.objects.create(
        name="Other",
        organization=org,
        is_default=True,
        is_active=True,
        created_by=owner,
    )
    return org, owner


def _member_client(org, workspace):
    member = User.objects.create_user(
        email=f"m14-member-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="M14 Member",
        organization=org,
        organization_role=OrganizationRoles.MEMBER,
    )
    membership = OrganizationMembership.no_workspace_objects.create(
        user=member,
        organization=org,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=member,
        workspace=workspace,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        organization_membership=membership,
        is_active=True,
    )
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=member)
    client.set_workspace(workspace)
    return client


def tool_call_entry(organization, **changes):
    record = json.loads((EXAMPLES_DIR / "mcp-tool-call-v1.json").read_text())
    record["org_id"] = str(organization.id)
    record.update(changes)
    return record
