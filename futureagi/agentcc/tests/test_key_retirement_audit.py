"""A key deletion completes only once the gateway has recorded its revocation,
and one the gateway could not confirm is audited as such."""

from unittest.mock import MagicMock, patch

import pytest

from accounts.models.audit_log import AuditAction, AuditLog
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


def test_retire_key_completes_and_is_audited_as_unconfirmed(
    gateway, organization, workspace
):
    key = _key(organization, workspace, "key_not_held")
    gateway.revoke_key.side_effect = GatewayClientError(
        "Gateway returned 503: key not held here",
        status_code=503,
        error_code=auth_bridge.KEY_NOT_HELD_TOMBSTONED,
    )

    auth_bridge.retire_key(key)

    stored = AgentccAPIKey._base_manager.get(id=key.id)
    assert stored.status == AgentccAPIKey.REVOKED
    assert stored.deleted is True
    (entry,) = AuditLog.no_workspace_objects.filter(
        target_id=key.id, action=AuditAction.GATEWAY_KEY_REVOKED
    )
    assert entry.metadata["gateway_key_id"] == "key_not_held"
    assert entry.metadata["gateway_unconfirmed"] is True
    assert entry.metadata["gateway_error_code"] == auth_bridge.KEY_NOT_HELD_TOMBSTONED


@pytest.mark.parametrize(
    "status_code, error_code",
    [
        (503, "revocation_not_broadcast"),
        (503, "key_not_held_id_broadcast"),
        (503, None),
        (502, "key_not_held_tombstoned"),
        (None, None),
    ],
    ids=["not-broadcast", "unknown-code", "no-code", "other-status", "transport"],
)
def test_retire_key_keeps_the_key_on_any_other_refusal(
    gateway, organization, workspace, status_code, error_code
):
    key = _key(organization, workspace, "key_refused")
    gateway.revoke_key.side_effect = GatewayClientError(
        "refused", status_code=status_code, error_code=error_code
    )

    with pytest.raises(GatewayClientError):
        auth_bridge.retire_key(key)

    key.refresh_from_db()
    assert key.status == AgentccAPIKey.ACTIVE
    assert key.deleted is False
    assert not AuditLog.no_workspace_objects.filter(target_id=key.id).exists()


def test_a_404_still_completes_without_an_unconfirmed_mark(
    gateway, organization, workspace
):
    key = _key(organization, workspace, "key_absent")
    gateway.revoke_key.side_effect = GatewayClientError(
        "Gateway returned 404", status_code=404, error_code="key_not_found"
    )

    auth_bridge.retire_key(key)

    assert AgentccAPIKey._base_manager.get(id=key.id).deleted is True
    assert not AuditLog.no_workspace_objects.filter(target_id=key.id).exists()
