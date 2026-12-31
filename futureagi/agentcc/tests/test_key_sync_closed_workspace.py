"""A gateway key left active in a deleted workspace goes on working.

Deleting a workspace, or switching it off, leaves the keys made in it to the
organization's applications, so neither a Sync nor the gateway's key list ends
such a key. The keys of agents and deployment grants are made for one workspace:
they end with it.
"""

import hashlib
import uuid
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone

from accounts.models.workspace import Workspace
from agentcc.models import AgentccDeploymentGrant, AgentccEEAgentKey
from agentcc.models.api_key import AgentccAPIKey
from agentcc.services import auth_bridge
from agentcc.services.gateway_client import GatewayClientError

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
        key_hash=hashlib.sha256(gateway_key_id.encode()).hexdigest(),
        key_prefix=f"{gateway_key_id}...",
        **fields,
    )


def _agent_key(organization, workspace, gateway_key_id):
    key = _key(organization, workspace, gateway_key_id)
    AgentccEEAgentKey.objects.create(
        organization=organization, workspace=workspace, api_key=key
    )
    return key


def _grant_key(organization, workspace, gateway_key_id, parent):
    key = _key(organization, workspace, gateway_key_id)
    AgentccDeploymentGrant.objects.create(
        api_key=key,
        parent_key=parent,
        organization=organization,
        workspace=workspace,
        deployment_id="dep-1",
        spend_cap_micros=1_000_000,
        expires_at=timezone.now() + timedelta(days=3),
        idempotency_key_sha256=uuid.uuid4().hex * 2,
        request_sha256=uuid.uuid4().hex * 2,
    )
    return key


def _held_by_gateway(organization, *keys):
    return {
        "data": [
            {
                "id": key.gateway_key_id,
                "key_prefix": key.key_prefix,
                "status": "active",
                "source": "sync",
                "metadata": {"org_id": str(organization.id)},
            }
            for key in keys
        ]
    }


def _loadable(organization):
    return set(
        auth_bridge.gateway_loadable_keys(organization).values_list(
            "gateway_key_id", flat=True
        )
    )


def test_sync_keeps_and_restores_an_active_key_of_a_deleted_workspace(
    gateway, organization, closed
):
    held = _key(organization, closed, "key_held")
    lost = _key(organization, closed, "key_lost")
    gateway.list_keys.return_value = _held_by_gateway(organization, held)
    gateway.import_keys.return_value = {"loaded": 1}

    auth_bridge.sync_keys(org=organization)

    gateway.revoke_key.assert_not_called()
    for key in (held, lost):
        key.refresh_from_db()
        assert key.status == AgentccAPIKey.ACTIVE
        assert key.workspace_id == closed.id
    (pushed,) = gateway.import_keys.call_args.args
    assert [item["id"] for item in pushed] == ["key_lost"]


def test_sync_pushes_a_rotated_key_of_a_deleted_workspace(
    gateway, organization, closed
):
    rotated = _key(
        organization, closed, "key_rotated", secret_rotated_at=timezone.now()
    )
    gateway.list_keys.return_value = _held_by_gateway(organization, rotated)

    auth_bridge.sync_keys(org=organization)

    gateway.revoke_key.assert_not_called()
    (pushed,) = gateway.import_keys.call_args.args
    assert [item["id"] for item in pushed] == ["key_rotated"]


def test_a_revoked_key_of_a_deleted_workspace_is_never_loaded_again(
    gateway, organization, closed
):
    revoked = _key(organization, closed, "key_revoked", status=AgentccAPIKey.REVOKED)
    # The gateway missed the revoke, so it still lists the key as active.
    gateway.list_keys.return_value = _held_by_gateway(organization, revoked)

    auth_bridge.sync_keys(org=organization)

    gateway.revoke_key.assert_called_once_with("key_revoked")
    revoked.refresh_from_db()
    assert revoked.status == AgentccAPIKey.REVOKED
    gateway.import_keys.assert_not_called()
    assert _loadable(organization) == set()


def test_agent_and_grant_keys_end_with_their_workspace(
    gateway, organization, workspace, closed
):
    open_agent = _agent_key(organization, workspace, "key_open_agent")
    agent = _agent_key(organization, closed, "key_agent")
    grant = _grant_key(organization, closed, "key_grant", parent=agent)
    _agent_key(organization, closed, "key_lost_agent")
    gateway.list_keys.return_value = _held_by_gateway(
        organization, open_agent, agent, grant
    )

    assert _loadable(organization) == {"key_open_agent"}

    auth_bridge.sync_keys(org=organization)

    revoked = {call.args[0] for call in gateway.revoke_key.call_args_list}
    assert revoked == {"key_agent", "key_grant"}
    for key, status in (
        (open_agent, AgentccAPIKey.ACTIVE),
        (agent, AgentccAPIKey.REVOKED),
        (grant, AgentccAPIKey.REVOKED),
    ):
        key.refresh_from_db()
        assert key.status == status
    # None of them is pushed back to the gateway.
    gateway.import_keys.assert_not_called()


def test_sync_keeps_an_ended_agent_key_until_the_revoke_is_confirmed(
    gateway, organization, closed
):
    held = _agent_key(organization, closed, "key_unconfirmed")
    gateway.list_keys.return_value = _held_by_gateway(organization, held)
    gateway.revoke_key.side_effect = GatewayClientError("unavailable", status_code=503)

    auth_bridge.sync_keys(org=organization)

    held.refresh_from_db()
    assert held.status == AgentccAPIKey.ACTIVE
    gateway.import_keys.assert_not_called()
