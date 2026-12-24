"""A gateway key left active in a deleted workspace goes on working.

Deleting a workspace revokes its keys (accounts/tests/test_workspace.py). v1.68.0
only switched the workspace off, and the services that use its keys kept working,
so neither a Sync nor the gateway's key list ends such a key.
"""

from unittest.mock import MagicMock, patch

import pytest

from accounts.models.workspace import Workspace
from agentcc.models.api_key import AgentccAPIKey
from agentcc.services import auth_bridge

pytestmark = [pytest.mark.integration, pytest.mark.django_db]


@pytest.fixture
def gateway():
    client = MagicMock()
    with patch("agentcc.services.auth_bridge.get_gateway_client", return_value=client):
        yield client


@pytest.fixture
def closed(organization, user):
    return Workspace.no_workspace_objects.create(
        name="Deleted workspace",
        organization=organization,
        is_default=False,
        is_active=False,
        created_by=user,
    )


def _key(organization, workspace, gateway_key_id, **fields):
    return AgentccAPIKey.objects.create(
        gateway_key_id=gateway_key_id,
        name=gateway_key_id,
        organization=organization,
        workspace=workspace,
        **fields,
    )


def _held_by_gateway(organization, gateway_key_id, key_prefix):
    return {
        "data": [
            {
                "id": gateway_key_id,
                "key_prefix": key_prefix,
                "status": "active",
                "source": "sync",
                "metadata": {"org_id": str(organization.id)},
            }
        ]
    }


def test_sync_keeps_and_restores_an_active_key_of_a_deleted_workspace(
    gateway, organization, closed
):
    held = _key(
        organization,
        closed,
        "key_held_by_gateway",
        key_hash="6" * 64,
        key_prefix="sk-h...",
    )
    lost = _key(organization, closed, "key_lost_by_gateway", key_hash="7" * 64)
    gateway.list_keys.return_value = _held_by_gateway(
        organization, "key_held_by_gateway", "sk-h..."
    )
    gateway.import_keys.return_value = {"loaded": 1}

    auth_bridge.sync_keys(org=organization)

    gateway.revoke_key.assert_not_called()
    for key in (held, lost):
        key.refresh_from_db()
        assert key.status == AgentccAPIKey.ACTIVE
        assert key.workspace_id == closed.id
    (pushed,) = gateway.import_keys.call_args.args
    assert [item["id"] for item in pushed] == ["key_lost_by_gateway"]


def test_a_key_revoked_with_its_workspace_is_never_loaded_again(
    gateway, organization, closed
):
    revoked = _key(
        organization,
        closed,
        "key_revoked",
        key_hash="8" * 64,
        key_prefix="sk-r...",
        status=AgentccAPIKey.REVOKED,
    )
    # The gateway missed the revoke, so it still lists the key as active.
    gateway.list_keys.return_value = _held_by_gateway(
        organization, "key_revoked", "sk-r..."
    )

    auth_bridge.sync_keys(org=organization)

    gateway.revoke_key.assert_called_once_with("key_revoked")
    revoked.refresh_from_db()
    assert revoked.status == AgentccAPIKey.REVOKED
    gateway.import_keys.assert_not_called()
    loadable = auth_bridge.gateway_loadable_keys(organization)
    assert not loadable.filter(workspace=closed).exists()
