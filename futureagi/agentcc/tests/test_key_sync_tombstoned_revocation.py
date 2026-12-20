"""Tests verifying key sync and revoke_key treat 503 key_not_held_tombstoned
as a recorded revocation while leaving code-less 503 unconfirmed."""

import uuid
from unittest.mock import MagicMock, patch

import pytest

from accounts.models.organization import Organization
from agentcc.models.api_key import AgentccAPIKey
from agentcc.services.auth_bridge import (
    KEY_NOT_HELD_TOMBSTONED_CODE,
    _revoke_on_gateway,
    retire_key,
    revoke_key,
    sync_keys,
)
from agentcc.services.gateway_client import GatewayClient, GatewayClientError

pytestmark = pytest.mark.django_db


def _make_org_and_key(status=AgentccAPIKey.ACTIVE):
    org = Organization.objects.create(name=f"Org-Sync-{uuid.uuid4().hex[:6]}")
    key = AgentccAPIKey.no_workspace_objects.create(
        organization=org,
        gateway_key_id=f"gw-{uuid.uuid4().hex[:10]}",
        key_prefix="fi_test",
        name="SyncKey",
        status=status,
    )
    return org, key


def test_revoke_key_treats_503_tombstoned_as_recorded_without_warning():
    """503 key_not_held_tombstoned returns gateway_failed=False; code-less 503
    returns gateway_failed=True."""
    _org, key1 = _make_org_and_key()
    _org2, key2 = _make_org_and_key()

    tombstone_client = MagicMock()
    tombstone_client.revoke_key.side_effect = GatewayClientError(
        "Gateway returned 503",
        status_code=503,
        error_code=KEY_NOT_HELD_TOMBSTONED_CODE,
    )
    with patch(
        "agentcc.services.auth_bridge.get_gateway_client", return_value=tombstone_client
    ):
        updated1, gateway_failed1 = revoke_key(key1)

    assert updated1.status == AgentccAPIKey.REVOKED
    assert gateway_failed1 is False

    codeless_client = MagicMock()
    codeless_client.revoke_key.side_effect = GatewayClientError(
        "Gateway returned 503",
        status_code=503,
    )
    with patch(
        "agentcc.services.auth_bridge.get_gateway_client", return_value=codeless_client
    ):
        updated2, gateway_failed2 = revoke_key(key2)

    assert updated2.status == AgentccAPIKey.REVOKED
    assert gateway_failed2 is True


def test_revoke_on_gateway_and_sync_keys_handle_tombstoned_vs_codeless_503():
    """_revoke_on_gateway treats 503 key_not_held_tombstoned as recorded (True)
    and code-less 503 or other 503 codes as unconfirmed (False)."""
    tomb_client = MagicMock()
    tomb_client.revoke_key.side_effect = GatewayClientError(
        "tombstoned",
        status_code=503,
        error_code=KEY_NOT_HELD_TOMBSTONED_CODE,
    )
    assert _revoke_on_gateway(tomb_client, "gw-1") is True

    codeless_client = MagicMock()
    codeless_client.revoke_key.side_effect = GatewayClientError(
        "unavailable",
        status_code=503,
    )
    assert _revoke_on_gateway(codeless_client, "gw-2") is False

    other_code_client = MagicMock()
    other_code_client.revoke_key.side_effect = GatewayClientError(
        "overloaded",
        status_code=503,
        error_code="gateway_overloaded",
    )
    assert _revoke_on_gateway(other_code_client, "gw-3") is False

    # sync_keys completes cleanly when revoking a locally-REVOKED key gets 503 tombstoned
    org, revoked_key = _make_org_and_key(status=AgentccAPIKey.REVOKED)
    sync_client = MagicMock()
    sync_client.list_keys.return_value = {
        "data": [
            {
                "id": revoked_key.gateway_key_id,
                "key_prefix": revoked_key.key_prefix,
                "status": "active",
                "source": "sync",
                "metadata": {"org_id": str(org.id)},
            }
        ]
    }
    sync_client.revoke_key.side_effect = GatewayClientError(
        "tombstoned",
        status_code=503,
        error_code=KEY_NOT_HELD_TOMBSTONED_CODE,
    )
    with patch(
        "agentcc.services.auth_bridge.get_gateway_client", return_value=sync_client
    ):
        count = sync_keys(org=org)

    assert count == 1
    sync_client.revoke_key.assert_called_once_with(revoked_key.gateway_key_id)


def test_retire_key_treats_503_tombstoned_as_revoked():
    """retire_key completes deletion on 503 key_not_held_tombstoned but still
    raises on a code-less 503."""
    _org, key1 = _make_org_and_key()
    tomb_client = MagicMock()
    tomb_client.revoke_key.side_effect = GatewayClientError(
        "tombstoned",
        status_code=503,
        error_code=KEY_NOT_HELD_TOMBSTONED_CODE,
    )
    with patch(
        "agentcc.services.auth_bridge.get_gateway_client", return_value=tomb_client
    ):
        retire_key(key1)
    assert not AgentccAPIKey.no_workspace_objects.filter(pk=key1.pk).exists()

    _org2, key2 = _make_org_and_key()
    codeless_client = MagicMock()
    codeless_client.revoke_key.side_effect = GatewayClientError(
        "unavailable", status_code=503
    )
    with patch(
        "agentcc.services.auth_bridge.get_gateway_client", return_value=codeless_client
    ):
        with pytest.raises(GatewayClientError):
            retire_key(key2)


def test_gateway_client_parses_error_code_from_503_body():
    """GatewayClient._request extracts error.code from JSON error responses."""
    client = GatewayClient("http://gateway.test", admin_token="tok")
    fake_resp = MagicMock()
    fake_resp.status_code = 503
    fake_resp.text = '{"error": {"code": "key_not_held_tombstoned"}}'
    fake_resp.json.return_value = {"error": {"code": KEY_NOT_HELD_TOMBSTONED_CODE}}

    with patch("agentcc.services.gateway_client.httpx.Client") as mock_http:
        mock_http.return_value.__enter__.return_value.request.return_value = fake_resp
        with pytest.raises(GatewayClientError) as exc_info:
            client.revoke_key("gw-abc")

    assert exc_info.value.status_code == 503
    assert exc_info.value.error_code == KEY_NOT_HELD_TOMBSTONED_CODE
