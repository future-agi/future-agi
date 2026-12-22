"""Key sync revokes the keys of a deleted workspace and never pushes them back."""

from unittest.mock import MagicMock, patch

import pytest

from accounts.models.workspace import Workspace
from agentcc.models.api_key import AgentccAPIKey
from agentcc.services import auth_bridge
from agentcc.services.gateway_client import GatewayClientError

pytestmark = [pytest.mark.integration, pytest.mark.django_db]


@pytest.fixture
def gateway():
    client = MagicMock()
    with patch("agentcc.services.auth_bridge.get_gateway_client", return_value=client):
        yield client


def _key(organization, workspace, gateway_key_id, **fields):
    return AgentccAPIKey.objects.create(
        gateway_key_id=gateway_key_id,
        name=gateway_key_id,
        organization=organization,
        workspace=workspace,
        **fields,
    )


def test_sync_revokes_and_never_loads_a_deleted_workspace_s_keys(
    gateway, organization, workspace, user
):
    closed = Workspace.no_workspace_objects.create(
        name="Deleted workspace",
        organization=organization,
        is_default=False,
        is_active=False,
        created_by=user,
    )
    held = _key(
        organization,
        closed,
        "key_held_by_gateway",
        key_hash="6" * 64,
        key_prefix="sk-h...",
    )
    _key(organization, closed, "key_lost_by_gateway", key_hash="7" * 64)
    gateway.list_keys.return_value = {
        "data": [
            {
                "id": "key_held_by_gateway",
                "key_prefix": "sk-h...",
                "status": "active",
                "source": "sync",
                "metadata": {"org_id": str(organization.id)},
            }
        ]
    }

    auth_bridge.sync_keys(org=organization)

    gateway.revoke_key.assert_called_once_with("key_held_by_gateway")
    held.refresh_from_db()
    assert held.status == AgentccAPIKey.REVOKED
    # Neither key is pushed back to the gateway or offered to its startup pull.
    gateway.import_keys.assert_not_called()
    assert (
        not auth_bridge.gateway_loadable_keys(organization)
        .filter(workspace=closed)
        .exists()
    )


def test_sync_keeps_a_deleted_workspace_s_key_until_the_revoke_is_confirmed(
    gateway, organization, user
):
    closed = Workspace.no_workspace_objects.create(
        name="Deleted workspace",
        organization=organization,
        is_default=False,
        is_active=False,
        created_by=user,
    )
    held = _key(
        organization, closed, "key_unconfirmed", key_hash="8" * 64, key_prefix="sk-u..."
    )
    gateway.list_keys.return_value = {
        "data": [
            {
                "id": "key_unconfirmed",
                "key_prefix": "sk-u...",
                "status": "active",
                "source": "sync",
                "metadata": {"org_id": str(organization.id)},
            }
        ]
    }
    gateway.revoke_key.side_effect = GatewayClientError("unavailable", status_code=503)

    auth_bridge.sync_keys(org=organization)

    held.refresh_from_db()
    assert held.status == AgentccAPIKey.ACTIVE
    gateway.import_keys.assert_not_called()
