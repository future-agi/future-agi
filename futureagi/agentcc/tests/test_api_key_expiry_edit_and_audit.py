"""Changing a gateway key's expiry, and what the key audit entries record."""

from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone
from rest_framework import status

from accounts.models.audit_log import AuditAction, AuditLog
from agentcc.models import AgentccAPIKey
from agentcc.models.mcp_service_provisioning import AgentccEEAgentKey
from agentcc.services import ee_agent_key_policy
from agentcc.services.auth_bridge import gateway_key_payload

pytestmark = [pytest.mark.integration, pytest.mark.api, pytest.mark.django_db]

API_KEYS_URL = "/agentcc/api-keys/"


@pytest.fixture
def gateway():
    client = MagicMock()
    with patch("agentcc.services.auth_bridge.get_gateway_client", return_value=client):
        yield client


@pytest.fixture
def make_key(organization, workspace):
    def _make(**fields):
        return AgentccAPIKey.objects.create(
            **{
                "gateway_key_id": "key_expiry_edit",
                "name": "build-agent",
                "key_prefix": "sk-agentcc-a...",
                "key_hash": "a" * 64,
                "organization": organization,
                "workspace": workspace,
                **fields,
            }
        )

    return _make


def _patch(client, key, body):
    return client.patch(f"{API_KEYS_URL}{key.id}/", body, format="json")


def _audits(key, action):
    return list(AuditLog.no_workspace_objects.filter(target_id=key.id, action=action))


# --- Expiry -------------------------------------------------------------------


def test_an_expiry_is_set_moved_and_removed(auth_client, gateway, make_key):
    key = make_key()
    now = timezone.now()

    for expires_at in (now + timedelta(days=1), now + timedelta(days=30), None):
        resp = _patch(
            auth_client,
            key,
            {"expires_at": expires_at.isoformat() if expires_at else None},
        )

        assert resp.status_code == status.HTTP_200_OK, resp.content
        key.refresh_from_db()
        assert key.expires_at == expires_at
        assert resp.json()["result"]["status"] == "active"
        # What the gateway's key sync is given.
        assert gateway_key_payload(key)["expires_at"] == (
            expires_at.isoformat() if expires_at else None
        )
    # The gateway's update call has no expiry field and refuses unknown ones.
    gateway.update_key.assert_not_called()


def test_an_expiry_saves_together_with_the_other_fields(auth_client, gateway, make_key):
    key = make_key()
    expires_at = timezone.now() + timedelta(days=1)

    resp = _patch(
        auth_client, key, {"name": "renamed", "expires_at": expires_at.isoformat()}
    )

    assert resp.status_code == status.HTTP_200_OK, resp.content
    key.refresh_from_db()
    assert (key.name, key.expires_at) == ("renamed", expires_at)
    gateway.update_key.assert_called_once_with(key.gateway_key_id, name="renamed")


def test_an_update_without_an_expiry_keeps_it(auth_client, gateway, make_key):
    expires_at = timezone.now() + timedelta(days=1)
    key = make_key(expires_at=expires_at)

    assert _patch(auth_client, key, {"name": "renamed"}).status_code == 200

    key.refresh_from_db()
    assert key.expires_at == expires_at


def test_a_past_expiry_is_refused(auth_client, gateway, make_key):
    key = make_key()

    resp = _patch(
        auth_client,
        key,
        {
            "name": "renamed",
            "expires_at": (timezone.now() - timedelta(minutes=1)).isoformat(),
        },
    )

    assert resp.status_code == status.HTTP_400_BAD_REQUEST
    assert "Expiry must be in the future." in resp.content.decode()
    key.refresh_from_db()
    assert (key.name, key.expires_at) == ("build-agent", None)
    gateway.update_key.assert_not_called()


@pytest.mark.parametrize("extend", [True, False], ids=["later", "removed"])
def test_an_expired_key_is_not_brought_back(auth_client, gateway, make_key, extend):
    expired_at = timezone.now() - timedelta(minutes=1)
    key = make_key(expires_at=expired_at)
    later = (timezone.now() + timedelta(days=1)).isoformat()

    resp = _patch(auth_client, key, {"expires_at": later if extend else None})

    assert resp.status_code == status.HTTP_400_BAD_REQUEST
    assert "Create a new key." in resp.content.decode()
    key.refresh_from_db()
    assert key.expires_at == expired_at


def test_a_platform_issued_agent_key_expires_no_later(
    auth_client, gateway, make_key, organization, workspace
):
    expires_at = timezone.now() + timedelta(days=30)
    key = make_key(expires_at=expires_at)
    AgentccEEAgentKey.objects.create(
        organization=organization, workspace=workspace, api_key=key
    )

    for refused in ((expires_at + timedelta(days=1)).isoformat(), None):
        resp = _patch(auth_client, key, {"expires_at": refused})
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert ee_agent_key_policy.EXPIRY_FIXED in resp.json()["result"]
    key.refresh_from_db()
    assert key.expires_at == expires_at

    earlier = expires_at - timedelta(days=1)
    resp = _patch(auth_client, key, {"expires_at": earlier.isoformat()})
    assert resp.status_code == status.HTTP_200_OK, resp.content
    key.refresh_from_db()
    assert key.expires_at == earlier


def test_a_secret_rotation_keeps_the_expiry(auth_client, gateway, make_key):
    key = make_key()
    expires_at = timezone.now() + timedelta(days=1)
    _patch(auth_client, key, {"expires_at": expires_at.isoformat()})

    resp = auth_client.post(f"{API_KEYS_URL}{key.id}/rotate-secret/", {}, format="json")

    assert resp.status_code == status.HTTP_200_OK, resp.content
    key.refresh_from_db()
    assert key.expires_at == expires_at
    ((pushed,),) = [call.args[0] for call in gateway.import_keys.call_args_list]
    assert pushed["expires_at"] == expires_at.isoformat()


# --- Audit entries -------------------------------------------------------------


def test_an_update_audit_names_the_key_and_only_the_changed_fields(
    auth_client, gateway, make_key
):
    key = make_key(owner="ops", allowed_models=["openai/gpt-4o"])

    # The console's edit form sends every field.
    resp = _patch(
        auth_client,
        key,
        {
            "name": "build-agent",
            "owner": "platform",
            "allowed_models": ["openai/gpt-4o"],
            "allowed_providers": [],
            "expires_at": (timezone.now() + timedelta(days=1)).isoformat(),
        },
    )

    assert resp.status_code == status.HTTP_200_OK, resp.content
    (entry,) = _audits(key, AuditAction.GATEWAY_KEY_UPDATED)
    assert entry.changes == {"updated_fields": ["expires_at", "owner"]}
    assert entry.metadata["key_name"] == "build-agent"


def test_an_update_that_changes_nothing_is_not_audited(auth_client, gateway, make_key):
    key = make_key(owner="ops")

    resp = _patch(auth_client, key, {"name": "build-agent", "owner": "ops"})

    assert resp.status_code == status.HTTP_200_OK, resp.content
    assert _audits(key, AuditAction.GATEWAY_KEY_UPDATED) == []


def test_a_delete_is_audited(auth_client, user, gateway, make_key):
    key = make_key()

    resp = auth_client.delete(f"{API_KEYS_URL}{key.id}/")

    assert resp.status_code == status.HTTP_204_NO_CONTENT
    (entry,) = _audits(key, AuditAction.GATEWAY_KEY_REVOKED)
    assert entry.actor_id == user.id
    assert entry.changes == {"deleted": True}
    assert entry.metadata == {
        "key_name": "build-agent",
        "key_prefix": "sk-agentcc-a...",
        "gateway_key_id": "key_expiry_edit",
    }


@pytest.mark.parametrize(
    "path, action",
    [
        ("revoke", AuditAction.GATEWAY_KEY_REVOKED),
        ("rotate-secret", AuditAction.GATEWAY_KEY_SECRET_ROTATED),
    ],
)
def test_revoke_and_rotation_audits_name_the_key(
    auth_client, gateway, make_key, path, action
):
    key = make_key()

    resp = auth_client.post(f"{API_KEYS_URL}{key.id}/{path}/", {}, format="json")

    assert resp.status_code == status.HTTP_200_OK, resp.content
    (entry,) = _audits(key, action)
    assert entry.metadata["key_name"] == "build-agent"
