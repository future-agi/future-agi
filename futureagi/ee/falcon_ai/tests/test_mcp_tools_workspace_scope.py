"""Connector tools load only from workspaces the caller may use.

A caller that names a workspace gets that workspace's connectors. A caller
that names none (an agent evaluation whose run has no workspace) gets what
the organization's default workspace sees, never another workspace's
connectors.
"""

import uuid

import pytest

from accounts.models.workspace import Workspace
from ee.falcon_ai.mcp_tools import load_mcp_tools
from ee.falcon_ai.models import MCPConnector
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = [pytest.mark.requires_ee, pytest.mark.django_db]

TOOL = {
    "name": "lookup",
    "description": "Look a value up",
    "inputSchema": {"type": "object", "properties": {}},
}


def _workspace(user, is_default=False):
    return Workspace.objects.create(
        name=f"Connector Workspace {uuid.uuid4().hex[:6]}",
        organization=user.organization,
        is_default=is_default,
        is_active=True,
        created_by=user,
    )


def _connector(user, workspace):
    return MCPConnector.no_workspace_objects.create(
        organization=user.organization,
        workspace=workspace,
        name=f"Notes {uuid.uuid4().hex[:6]}",
        server_url="https://mcp.example.com/mcp",
        created_by=user,
        is_active=True,
        is_verified=True,
        discovered_tools=[TOOL],
    )


def _loaded_connector_ids(organization, workspace):
    # No request context, as in an evaluation worker thread.
    clear_workspace_context()
    tools = load_mcp_tools(organization, workspace)
    return {tool._connector.id for tool in tools}


def test_no_workspace_loads_only_default_workspace_connectors(user, workspace):
    assert workspace.is_default
    default_connector = _connector(user, workspace)
    other_connector = _connector(user, _workspace(user))

    loaded = _loaded_connector_ids(user.organization, None)

    assert default_connector.id in loaded
    assert other_connector.id not in loaded


def test_a_named_workspace_loads_its_own_connectors(user, workspace):
    other = _workspace(user)
    default_connector = _connector(user, workspace)
    other_connector = _connector(user, other)

    loaded = _loaded_connector_ids(user.organization, other)

    assert other_connector.id in loaded
    assert default_connector.id not in loaded
