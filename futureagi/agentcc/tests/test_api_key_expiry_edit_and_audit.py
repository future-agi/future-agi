"""Changing a gateway key's expiry, and what the key audit entries record."""

import hashlib
import json
from datetime import UTC, datetime, timedelta
from functools import partial
from unittest.mock import MagicMock, patch

import httpx
import pytest
from django.utils import timezone
from rest_framework import status

from accounts.models.audit_log import AuditAction, AuditLog
from agentcc.models import AgentccAPIKey, AgentccDeploymentGrant
from agentcc.models.mcp_service_provisioning import AgentccEEAgentKey
from agentcc.services import ee_agent_key_policy
from agentcc.services.auth_bridge import gateway_key_payload, provision_key
from agentcc.services.gateway_client import GatewayClient, GatewayClientError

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
        # The gateway that takes the call has it before that sync.
        gateway.update_key.assert_called_once_with(
            key.gateway_key_id, expires_at=expires_at
        )
        gateway.update_key.reset_mock()


def test_an_expiry_saves_together_with_the_other_fields(auth_client, gateway, make_key):
    key = make_key()
    expires_at = timezone.now() + timedelta(days=1)

    resp = _patch(
        auth_client, key, {"name": "renamed", "expires_at": expires_at.isoformat()}
    )

    assert resp.status_code == status.HTTP_200_OK, resp.content
    key.refresh_from_db()
    assert (key.name, key.expires_at) == ("renamed", expires_at)
    gateway.update_key.assert_called_once_with(
        key.gateway_key_id, name="renamed", expires_at=expires_at
    )


@pytest.mark.parametrize("method", ["patch", "put"])
def test_an_update_without_an_expiry_keeps_it(auth_client, gateway, make_key, method):
    expires_at = timezone.now() + timedelta(days=1)
    key = make_key(expires_at=expires_at)

    resp = getattr(auth_client, method)(
        f"{API_KEYS_URL}{key.id}/", {"name": "renamed"}, format="json"
    )

    assert resp.status_code == status.HTTP_200_OK, resp.content
    key.refresh_from_db()
    assert (key.name, key.expires_at) == ("renamed", expires_at)
    gateway.update_key.assert_called_once_with(key.gateway_key_id, name="renamed")


def test_an_expiry_travels_beside_the_body(monkeypatch):
    """A gateway that predates it refuses a body field that it does not know,
    but not a parameter."""
    requests = []

    def transport(request):
        requests.append(request)
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(
        httpx, "Client", partial(httpx.Client, transport=httpx.MockTransport(transport))
    )
    client = GatewayClient("https://gateway.test")
    expires_at = datetime(2030, 1, 2, 3, 4, 5, 678000, tzinfo=UTC)

    client.update_key("key-1", name="renamed", expires_at=expires_at)
    client.update_key("key-1", sync_version=7, expires_at=None)
    client.update_key("key-1", name="renamed")

    assert [
        (dict(request.url.params), json.loads(request.content)) for request in requests
    ] == [
        ({"expires_at": "2030-01-02T03:04:05.678000+00:00"}, {"name": "renamed"}),
        ({"sync_version": "7", "expires_at": ""}, {}),
        ({}, {"name": "renamed"}),
    ]


def test_an_expiry_is_stored_while_the_gateway_is_down(auth_client, gateway, make_key):
    gateway.update_key.side_effect = GatewayClientError("connection refused")
    key = make_key()
    expires_at = timezone.now() + timedelta(days=1)

    resp = _patch(auth_client, key, {"expires_at": expires_at.isoformat()})

    assert resp.status_code == status.HTTP_200_OK, resp.content
    key.refresh_from_db()
    assert key.expires_at == expires_at


def test_an_expiry_from_the_key_metadata_is_stored(gateway, organization, user):
    """The gateway turns ttl_seconds into an expiry; its key sync takes the
    stored one, so a row without it would end that expiry."""
    expires_at = timezone.now() + timedelta(hours=1)
    gateway.create_key.return_value = {
        "id": "key_ttl",
        "key": "sk-agentcc-" + "c" * 48,
        "key_prefix": "sk-agentcc-c...",
        "expires_at": expires_at.isoformat(),
    }

    key, _ = provision_key(
        "ttl", user=user, organization=organization, metadata={"ttl_seconds": "3600"}
    )

    key.refresh_from_db()
    assert key.expires_at == expires_at
    assert gateway_key_payload(key)["expires_at"] == expires_at.isoformat()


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


@pytest.fixture
def make_grant(make_key, organization, workspace):
    """A deployment grant of ``parent``, with a key of its own."""

    def _make(parent, slug, expires_at):
        return AgentccDeploymentGrant.objects.create(
            api_key=make_key(
                gateway_key_id=f"key_{slug}",
                key_hash=hashlib.sha256(slug.encode()).hexdigest(),
                expires_at=expires_at,
            ),
            parent_key=parent,
            organization=organization,
            workspace=workspace,
            deployment_id=slug,
            spend_cap_micros=1_000_000,
            expires_at=expires_at,
            idempotency_key_sha256=hashlib.sha256(slug.encode()).hexdigest(),
            request_sha256="b" * 64,
        )

    return _make


def _expiries(grant):
    grant.refresh_from_db()
    key = AgentccAPIKey.no_workspace_objects.get(pk=grant.api_key_id)
    return grant.expires_at, key.expires_at


def test_an_earlier_expiry_shortens_the_keys_live_grants(
    auth_client, gateway, make_key, make_grant
):
    now = timezone.now()
    parent = make_key(expires_at=now + timedelta(days=30))
    long, short, revoked = (
        make_grant(parent, slug, now + timedelta(days=days))
        for slug, days in (("long", 6), ("short", 1), ("revoked", 6))
    )
    revoked.revoked_at = now
    revoked.save(update_fields=["revoked_at"])
    version = AgentccAPIKey.no_workspace_objects.get(pk=long.api_key_id).sync_version

    ends = now + timedelta(days=2)
    resp = _patch(auth_client, parent, {"expires_at": ends.isoformat()})

    assert resp.status_code == status.HTTP_200_OK, resp.content
    assert _expiries(long) == (ends, ends)
    assert _expiries(short) == (now + timedelta(days=1),) * 2
    assert _expiries(revoked) == (now + timedelta(days=6),) * 2
    # A higher version is what makes the gateway take the changed row.
    grant_key = AgentccAPIKey.no_workspace_objects.get(pk=long.api_key_id)
    assert grant_key.sync_version > version

    # A later expiry on the parent gives a grant no time back.
    later = (now + timedelta(days=20)).isoformat()
    assert _patch(auth_client, parent, {"expires_at": later}).status_code == 200
    assert _expiries(long) == (ends, ends)


def test_a_parent_and_its_grants_are_shortened_together_or_not_at_all(
    auth_client, gateway, make_key, make_grant
):
    now = timezone.now()
    before = now + timedelta(days=6)
    parent = make_key(expires_at=before)
    grant = make_grant(parent, "atomic", before)

    with patch.object(AgentccDeploymentGrant, "save", side_effect=RuntimeError("db")):
        resp = _patch(
            auth_client, parent, {"expires_at": (now + timedelta(days=2)).isoformat()}
        )

    assert resp.status_code == status.HTTP_400_BAD_REQUEST
    parent.refresh_from_db()
    assert parent.expires_at == before
    assert _expiries(grant) == (before, before)


def test_a_grant_row_follows_its_own_keys_earlier_expiry(
    auth_client, gateway, make_key, make_grant
):
    now = timezone.now()
    parent = make_key(expires_at=now + timedelta(days=30))
    grant = make_grant(parent, "own", now + timedelta(days=6))
    ends = now + timedelta(days=2)

    resp = _patch(auth_client, grant.api_key, {"expires_at": ends.isoformat()})

    assert resp.status_code == status.HTTP_200_OK, resp.content
    assert _expiries(grant) == (ends, ends)
    parent.refresh_from_db()
    assert parent.expires_at == now + timedelta(days=30)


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
