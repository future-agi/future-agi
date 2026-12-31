"""Rotate and Expiry on a gateway key, with the requests the web app sends.

Rotate posts the key's settings to the create address with ``rotates_key_id``
and ``revoke_rotated_key``. The answer must be the same key with a new secret,
the old secret ended, and never a second live key.
"""

import hashlib
import json
import uuid
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework import status

from accounts.models import OrgApiKey
from accounts.models.audit_log import AuditAction, AuditLog
from accounts.models.organization import Organization
from agentcc.contracts.gateway_admin import CreateKeyRequest, ImportKeysRequest
from agentcc.models import AgentccAPIKey
from agentcc.models.deployment_grant import AgentccDeploymentGrant
from agentcc.models.mcp_service_provisioning import AgentccEEAgentKey
from agentcc.services import auth_bridge
from agentcc.services.gateway_client import GatewayClientError
from agentcc.tests.test_api_key_writer_permissions import _make_user
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context
from tfc.tests.sign_in import SignedInClient, password_sign_in

pytestmark = [pytest.mark.integration, pytest.mark.api, pytest.mark.django_db]

API_KEYS_URL = "/agentcc/api-keys/"
OLD_RAW = "sk-agentcc-" + "a" * 48


def _sha(raw):
    return hashlib.sha256(raw.encode()).hexdigest()


OLD_HASH = _sha(OLD_RAW)


@pytest.fixture
def gateway():
    client = MagicMock()
    client.import_keys.return_value = {"received": 1, "loaded": 1}
    client.create_key.return_value = {
        "id": "key_created",
        "key": "sk-agentcc-" + "b" * 48,
        "key_prefix": "sk-agentcc-b...",
    }
    with patch.object(auth_bridge, "get_gateway_client", return_value=client):
        yield client


def _make_key(organization, **overrides):
    clear_workspace_context()
    fields = {
        "gateway_key_id": f"key_{uuid.uuid4().hex[:24]}",
        "key_prefix": OLD_RAW[:12] + "...",
        "key_hash": OLD_HASH,
        "name": "billing-service",
        "owner": "ops",
        "status": AgentccAPIKey.ACTIVE,
        "allowed_models": ["openai/gpt-4o"],
        "allowed_providers": ["openai"],
        "metadata": {
            "org_id": str(organization.pk),
            "env": "prod",
            "rate_limit_rpm": "60",
            "allowed_ips": "10.0.0.0/8",
        },
        "metadata_enforcement": "reject",
        "expires_at": timezone.now() + timedelta(days=30),
        "organization": organization,
    }
    fields.update(overrides)
    key = AgentccAPIKey.no_workspace_objects.create(**fields)
    if "workspace" not in overrides:
        AgentccAPIKey.no_workspace_objects.filter(pk=key.pk).update(workspace=None)
    key.refresh_from_db()
    return key


def _rotate_body(key, **overrides):
    """What useRotateApiKey posts (keys/rotate.js replacementPayload)."""
    return {
        "name": key.name,
        "owner": key.owner,
        "allowed_models": key.allowed_models,
        "allowed_providers": key.allowed_providers,
        "rate_limit_rpm": 60,
        "allowed_ips": ["10.0.0.0/8"],
        "metadata": {"env": "prod"},
        "rotates_key_id": str(key.id),
        "revoke_rotated_key": True,
        **overrides,
    }


def _count():
    return AgentccAPIKey._base_manager.count()


def _member(organization, workspace):
    return _make_user(
        organization,
        org_level=Level.MEMBER,
        org_role=OrganizationRoles.MEMBER,
        workspace=workspace,
        ws_level=Level.WORKSPACE_MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
    )


# --- Rotate -------------------------------------------------------------------


def test_rotate_gives_the_same_key_a_new_secret_and_ends_the_old_one(
    auth_client, user, gateway
):
    key = _make_key(user.organization, user=user)
    kept = (
        "gateway_key_id",
        "name",
        "owner",
        "user_id",
        "allowed_models",
        "allowed_providers",
        "metadata",
        "metadata_enforcement",
        "expires_at",
        "organization_id",
        "workspace_id",
    )
    before = {field: getattr(key, field) for field in kept}
    rows = _count()

    # A page that is behind must not change what the key may reach.
    response = auth_client.post(
        API_KEYS_URL,
        _rotate_body(key, allowed_models=[], allowed_providers=[]),
        format="json",
    )

    assert response.status_code == status.HTTP_201_CREATED, response.content
    result = response.json()["result"]
    raw_key = result["key"]
    assert raw_key.startswith("sk-agentcc-") and raw_key != OLD_RAW
    assert result["id"] == str(key.id)
    assert result["status"] == "active"
    assert result["rotation"] == {
        "status": "revoked",
        "expiry_copied": True,
        "gateway_revocation_confirmed": True,
    }
    assert result["previous_secret_active"] is False
    assert "key_hash" not in result and "previous_key_hash" not in result

    assert _count() == rows
    gateway.create_key.assert_not_called()
    key.refresh_from_db()
    assert {field: getattr(key, field) for field in kept} == before
    assert key.key_hash == _sha(raw_key)
    assert key.previous_key_hash == ""

    # The gateway replaces the secret under the same key ID.
    (sent,) = gateway.import_keys.call_args.args[0]
    ImportKeysRequest(keys=[sent])
    assert sent["id"] == key.gateway_key_id
    assert sent["key_hash"] == _sha(raw_key)
    assert sent["previous_key_expires_at"] and "previous_key_hash" not in sent
    assert sent["expires_at"] == key.expires_at.isoformat()
    assert sent["metadata"]["rate_limit_rpm"] == "60"

    # The new secret is shown once.
    detail = auth_client.get(f"{API_KEYS_URL}{key.id}/").json()["result"]
    assert raw_key not in json.dumps(detail)
    entry = AuditLog.objects.get(
        target_id=key.id, action=AuditAction.GATEWAY_KEY_SECRET_ROTATED
    )
    assert entry.actor_id == user.id
    assert entry.metadata["grace_period"] == "none"
    assert raw_key not in json.dumps([entry.changes, entry.metadata], default=str)


def test_rotate_also_ends_a_secret_still_in_its_grace_period(
    auth_client, user, gateway
):
    key = _make_key(
        user.organization,
        user=user,
        previous_key_hash=_sha("older"),
        previous_key_expires_at=timezone.now() + timedelta(days=5),
        secret_rotated_at=timezone.now(),
    )
    response = auth_client.post(API_KEYS_URL, _rotate_body(key), format="json")
    assert response.status_code == status.HTTP_201_CREATED, response.content
    key.refresh_from_db()
    assert key.previous_key_hash == ""
    assert not key.previous_secret_active()


def test_rotate_keeps_the_new_secret_when_the_gateway_is_unreachable(
    auth_client, user, gateway
):
    gateway.import_keys.side_effect = GatewayClientError("down", status_code=503)
    key = _make_key(user.organization, user=user)
    rows = _count()

    response = auth_client.post(API_KEYS_URL, _rotate_body(key), format="json")

    assert response.status_code == status.HTTP_201_CREATED, response.content
    result = response.json()["result"]
    assert result["rotation"]["status"] == "revoked"
    assert result["rotation"]["gateway_revocation_confirmed"] is False
    assert "could not be reached" in result["rotation"]["warning"]
    key.refresh_from_db()
    assert key.key_hash == _sha(result["key"])
    # The gateway's next key list carries the new secret, and not the old one.
    (listed,) = [
        auth_bridge.gateway_key_payload(row)
        for row in auth_bridge.gateway_loadable_keys(user.organization)
    ]
    assert listed["key_hash"] == key.key_hash
    assert _count() == rows


@pytest.mark.parametrize(
    "change, expected",
    [
        ({"rotates_key_id": str(uuid.uuid4())}, 404),
        ({"rotates_key_id": "not-a-key"}, 400),
        ({"revoke_rotated_key": False}, 400),
        ({"rotates_key_id": None}, 400),
    ],
)
def test_a_rotation_that_cannot_run_never_makes_a_key(
    auth_client, user, gateway, change, expected
):
    key = _make_key(user.organization, user=user)
    rows = _count()
    response = auth_client.post(
        API_KEYS_URL, _rotate_body(key, **change), format="json"
    )
    assert response.status_code == expected, response.content
    assert _count() == rows
    gateway.create_key.assert_not_called()
    key.refresh_from_db()
    assert key.key_hash == OLD_HASH


@pytest.mark.parametrize("missing", ["rotates_key_id", "revoke_rotated_key"])
def test_half_a_rotation_never_makes_a_key(auth_client, user, gateway, missing):
    key = _make_key(user.organization, user=user)
    body = _rotate_body(key)
    del body[missing]
    rows = _count()
    response = auth_client.post(API_KEYS_URL, body, format="json")
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert missing in str(response.json())
    assert _count() == rows
    gateway.create_key.assert_not_called()


@pytest.mark.parametrize(
    "state",
    [
        {"status": AgentccAPIKey.REVOKED},
        {"expires_at": timezone.now() - timedelta(minutes=1)},
    ],
    ids=["revoked", "expired"],
)
def test_a_key_that_no_longer_works_is_not_rotated(auth_client, user, gateway, state):
    key = _make_key(user.organization, user=user, **state)
    response = auth_client.post(API_KEYS_URL, _rotate_body(key), format="json")
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    gateway.import_keys.assert_not_called()
    key.refresh_from_db()
    assert key.key_hash == OLD_HASH


def test_another_organizations_key_is_not_found(auth_client, user, gateway):
    other = Organization.objects.create(name="Other Organization")
    key = _make_key(other)
    response = auth_client.post(API_KEYS_URL, _rotate_body(key), format="json")
    assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
    key.refresh_from_db()
    assert key.key_hash == OLD_HASH


def test_a_platform_key_is_not_rotated(auth_client, user, gateway):
    key = _make_key(user.organization, is_platform_key=True)
    response = auth_client.post(API_KEYS_URL, _rotate_body(key), format="json")
    assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
    key.refresh_from_db()
    assert key.key_hash == OLD_HASH


def test_a_member_rotates_only_their_own_key(user, workspace, gateway):
    organization = user.organization
    member = _member(organization, workspace)
    own = _make_key(organization, user=member)
    others = _make_key(organization, user=user, key_hash=_sha("someone else"))
    client = password_sign_in(member, workspace)

    refused = client.post(API_KEYS_URL, _rotate_body(others), format="json")
    assert refused.status_code == status.HTTP_403_FORBIDDEN, refused.content
    others.refresh_from_db()
    assert others.key_hash == _sha("someone else")

    rotated = client.post(API_KEYS_URL, _rotate_body(own), format="json")
    assert rotated.status_code == status.HTTP_201_CREATED, rotated.content
    own.refresh_from_db()
    assert own.key_hash == _sha(rotated.json()["result"]["key"])
    assert own.allowed_models == ["openai/gpt-4o"]


ROTATE_COMMANDS = ["rotate", "rotate-secret"]


def _rotate(client, key, command):
    """The two ways to give a key a new secret."""
    if command == "rotate":
        return client.post(API_KEYS_URL, _rotate_body(key), format="json")
    return client.post(
        f"{API_KEYS_URL}{key.id}/rotate-secret/",
        {"grace_period": "24h"},
        format="json",
    )


@pytest.mark.parametrize("command", ROTATE_COMMANDS)
def test_a_new_secret_goes_only_to_the_person_the_key_belongs_to(
    auth_client, user, workspace, gateway, command
):
    organization = user.organization
    member = _member(organization, workspace)
    key = _make_key(organization, user=member)

    # An organization Owner, who may change and revoke the key.
    refused = _rotate(auth_client, key, command)

    assert refused.status_code == status.HTTP_403_FORBIDDEN, refused.content
    assert refused.json()["result"] == (
        "Only the person this key belongs to can rotate its secret. You can "
        "revoke the key and create a new one."
    )
    gateway.import_keys.assert_not_called()
    key.refresh_from_db()
    assert key.key_hash == OLD_HASH
    assert key.previous_key_expires_at is None
    assert not AuditLog.objects.filter(
        target_id=key.id, action=AuditAction.GATEWAY_KEY_SECRET_ROTATED
    ).exists()

    rotated = _rotate(password_sign_in(member, workspace), key, command)
    assert rotated.status_code in (200, 201), rotated.content
    key.refresh_from_db()
    assert key.key_hash == _sha(rotated.json()["result"]["key"])


@pytest.mark.parametrize("command", ROTATE_COMMANDS)
def test_an_owner_rotates_their_own_key_and_a_key_that_belongs_to_no_one(
    auth_client, user, gateway, command
):
    for key_user in (user, None):
        key = _make_key(user.organization, user=key_user)
        rotated = _rotate(auth_client, key, command)
        assert rotated.status_code in (200, 201), (key_user, rotated.content)
        key.refresh_from_db()
        assert key.key_hash == _sha(rotated.json()["result"]["key"])


@pytest.mark.parametrize("command", ROTATE_COMMANDS)
def test_an_api_client_rotates_its_own_keys_and_keys_that_belong_to_no_one(
    organization, user, workspace, gateway, command
):
    org_api_key = OrgApiKey.no_workspace_objects.create(
        name="rotation-job",
        organization=organization,
        workspace=workspace,
        type="user",
        user=user,
        enabled=True,
    )
    client = SignedInClient()
    client.credentials(
        HTTP_X_API_KEY=org_api_key.api_key,
        HTTP_X_SECRET_KEY=org_api_key.secret_key,
    )
    created = client.post(API_KEYS_URL, {"name": "nightly-job"}, format="json")
    assert created.status_code == status.HTTP_201_CREATED, created.content
    own = AgentccAPIKey.no_workspace_objects.get(pk=created.json()["result"]["id"])

    for key in (own, _make_key(organization)):
        rotated = _rotate(client, key, command)
        assert rotated.status_code in (200, 201), rotated.content
        key.refresh_from_db()
        assert key.key_hash == _sha(rotated.json()["result"]["key"])


def test_an_owner_still_changes_and_revokes_a_members_key(
    auth_client, user, workspace, gateway
):
    member = _member(user.organization, workspace)
    key = _make_key(
        user.organization,
        user=member,
        previous_key_hash=_sha("older"),
        previous_key_expires_at=timezone.now() + timedelta(days=5),
        secret_rotated_at=timezone.now(),
    )
    url = f"{API_KEYS_URL}{key.id}/"

    renamed = auth_client.patch(url, {"name": "renamed"}, format="json")
    assert renamed.status_code == status.HTTP_200_OK, renamed.content
    ended = auth_client.post(f"{url}end-grace-period/")
    assert ended.status_code == status.HTTP_200_OK, ended.content
    revoked = auth_client.post(f"{url}revoke/")
    assert revoked.status_code == status.HTTP_200_OK, revoked.content

    gateway.revoke_key.assert_called_once_with(key.gateway_key_id)
    key.refresh_from_db()
    assert (key.name, key.status) == ("renamed", AgentccAPIKey.REVOKED)


def test_a_viewer_cannot_rotate(organization, user, workspace, gateway):
    viewer = _make_user(
        organization,
        org_level=Level.VIEWER,
        org_role=OrganizationRoles.MEMBER_VIEW_ONLY,
        workspace=workspace,
        ws_level=Level.WORKSPACE_MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
    )
    key = _make_key(organization, user=viewer)
    response = password_sign_in(viewer, workspace).post(
        API_KEYS_URL, _rotate_body(key), format="json"
    )
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    key.refresh_from_db()
    assert key.key_hash == OLD_HASH


def test_a_rotation_sends_the_limits_the_platform_set(organization, gateway):
    key = _make_key(organization)
    limits = {key.pk: {"scopes": "chat", "budget_limit_usd": "5"}}
    with patch.object(auth_bridge, "server_metadata_for_keys", return_value=limits):
        auth_bridge.rotate_key_secret(key, grace="none")
    (sent,) = gateway.import_keys.call_args.args[0]
    assert sent["metadata"]["scopes"] == "chat"
    assert sent["metadata"]["budget_limit_usd"] == "5"


# --- Expiry -------------------------------------------------------------------


def _future(days=7):
    return (timezone.now() + timedelta(days=days)).replace(microsecond=0)


def _js_iso(moment):
    """As Date.toISOString() writes it."""
    return moment.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def test_a_key_is_created_with_its_expiry(auth_client, user, gateway):
    expires = _future()
    response = auth_client.post(
        API_KEYS_URL,
        {
            "gateway_id": "default",
            "name": "temporary",
            "allowed_models": [],
            "allowed_providers": [],
            "expires_at": _js_iso(expires),
        },
        format="json",
    )
    assert response.status_code == status.HTTP_201_CREATED, response.content
    result = response.json()["result"]
    assert parse_datetime(result["expires_at"]) == expires
    assert result["status"] == "active"
    assert gateway.create_key.call_args.kwargs["expires_at"] == expires

    key = AgentccAPIKey.no_workspace_objects.get(pk=result["id"])
    assert key.expires_at == expires
    listed = auth_client.get(API_KEYS_URL).json()["result"]
    assert parse_datetime(listed[0]["expires_at"]) == expires
    # What every gateway replica loads in its key list.
    assert auth_bridge.gateway_key_payload(key)["expires_at"] == expires.isoformat()


@pytest.mark.parametrize("sent", [{}, {"expires_at": None}], ids=["left out", "null"])
def test_a_key_is_created_without_an_expiry(auth_client, user, gateway, sent):
    response = auth_client.post(
        API_KEYS_URL, {"name": "permanent", **sent}, format="json"
    )
    assert response.status_code == status.HTTP_201_CREATED, response.content
    assert response.json()["result"]["expires_at"] is None
    assert gateway.create_key.call_args.kwargs["expires_at"] is None


def test_the_gateway_create_request_carries_the_expiry():
    from agentcc.services.gateway_client import GatewayClient

    client = GatewayClient("http://gateway.test")
    expires = _future()
    with patch.object(client, "_request", return_value={}) as sent:
        client.create_key("k", expires_at=expires)
    body = sent.call_args.kwargs["json_body"]
    assert body["expires_at"] == expires.isoformat()
    CreateKeyRequest.model_validate(body)


@pytest.mark.parametrize("value", ["2000-01-01T00:00:00.000Z", "next week"])
def test_an_unusable_expiry_makes_no_key(auth_client, user, gateway, value):
    response = auth_client.post(
        API_KEYS_URL, {"name": "past", "expires_at": value}, format="json"
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert "expires_at" in str(response.json())
    gateway.create_key.assert_not_called()


def test_the_expiry_of_a_key_is_changed_and_removed(auth_client, user, gateway):
    key = _make_key(user.organization, user=user, expires_at=None)
    versions = [key.sync_version]
    url = f"{API_KEYS_URL}{key.id}/"
    # The dialog sends every field of its form with the expiry.
    form = {
        "name": key.name,
        "owner": key.owner,
        "allowed_models": key.allowed_models,
        "allowed_providers": key.allowed_providers,
    }
    for expires in (_future(2), _future(60), None):
        sent = _js_iso(expires) if expires else None
        response = auth_client.patch(url, {**form, "expires_at": sent}, format="json")
        assert response.status_code == status.HTTP_200_OK, response.content
        shown = response.json()["result"]["expires_at"]
        assert (parse_datetime(shown) if shown else None) == expires
        key.refresh_from_db()
        assert key.expires_at == expires
        versions.append(key.sync_version)
        # The gateway client sends expires_at as a query parameter outside the JSON body.
        assert gateway.update_key.call_args.kwargs["expires_at"] == expires
    # Each change is a newer version, which the gateway's key list applies.
    assert versions == sorted(set(versions))

    entry = AuditLog.objects.filter(
        target_id=key.id, action=AuditAction.GATEWAY_KEY_UPDATED
    ).latest("created_at")
    assert "expires_at" in entry.changes["updated_fields"]


def test_an_edit_without_the_expiry_keeps_it(auth_client, user, gateway):
    key = _make_key(user.organization, user=user)
    response = auth_client.patch(
        f"{API_KEYS_URL}{key.id}/", {"name": "renamed"}, format="json"
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    before = key.expires_at
    key.refresh_from_db()
    assert key.name == "renamed" and key.expires_at == before


def test_a_past_expiry_is_refused_and_nothing_else_is_saved(auth_client, user, gateway):
    key = _make_key(user.organization, user=user)
    response = auth_client.patch(
        f"{API_KEYS_URL}{key.id}/",
        {"name": "renamed", "expires_at": "2000-01-01T00:00:00Z"},
        format="json",
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert "Expiry must be in the future." in str(response.json())
    gateway.update_key.assert_not_called()
    key.refresh_from_db()
    assert key.name == "billing-service"


def test_an_expired_key_is_not_brought_back(auth_client, user, gateway):
    key = _make_key(
        user.organization,
        user=user,
        expires_at=timezone.now() - timedelta(minutes=1),
    )
    assert not auth_bridge.gateway_loadable_keys(user.organization).exists()
    response = auth_client.patch(
        f"{API_KEYS_URL}{key.id}/",
        {"expires_at": _js_iso(_future())},
        format="json",
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert "has expired" in str(response.json())
    assert not auth_bridge.gateway_loadable_keys(user.organization).exists()


def _make_fixed_life_key(user, workspace, kind):
    """A key Omega EE's provisioning API made: an agent key, or a grant of one."""
    key = _make_key(user.organization, user=user, owner="omega-ee")
    agent_key = key
    if kind == "grant":
        agent_key = _make_key(user.organization, key_hash=_sha("the grant's parent"))
    AgentccEEAgentKey.objects.create(
        organization=user.organization, workspace=workspace, api_key=agent_key
    )
    if kind == "grant":
        AgentccDeploymentGrant.objects.create(
            api_key=key,
            parent_key=agent_key,
            organization=user.organization,
            workspace=workspace,
            deployment_id="dep/1",
            spend_cap_micros=1_000_000,
            expires_at=key.expires_at,
            idempotency_key_sha256="a" * 64,
            request_sha256="b" * 64,
        )
    return key


@pytest.mark.parametrize("kind", ["agent key", "grant"])
def test_the_fixed_life_of_an_omega_ee_key_is_not_extended(
    auth_client, user, workspace, gateway, kind
):
    key = _make_fixed_life_key(user, workspace, kind)
    before = key.expires_at
    url = f"{API_KEYS_URL}{key.id}/"
    for send in (auth_client.patch, auth_client.put):
        for value in (None, _js_iso(before + timedelta(days=1))):
            response = send(url, {"name": "renamed", "expires_at": value}, "json")
            assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
            assert "cannot be removed or moved later" in str(response.json())
            key.refresh_from_db()
            assert key.expires_at == before and key.name == "billing-service"
    gateway.update_key.assert_not_called()


@pytest.mark.parametrize("kind", ["agent key", "grant"])
def test_an_omega_ee_key_is_renamed_and_ends_earlier(
    auth_client, user, workspace, gateway, kind
):
    key = _make_fixed_life_key(user, workspace, kind)
    before = key.expires_at
    earlier = (before - timedelta(days=1)).replace(microsecond=0)
    for change, expires in (
        ({"name": "renamed"}, before),
        ({"expires_at": before.isoformat()}, before),
        ({"expires_at": _js_iso(earlier)}, earlier),
    ):
        response = auth_client.patch(f"{API_KEYS_URL}{key.id}/", change, format="json")
        assert response.status_code == status.HTTP_200_OK, response.content
        key.refresh_from_db()
        assert key.expires_at == expires
    assert key.name == "renamed"


def test_a_member_cannot_lengthen_the_life_of_their_key(user, workspace, gateway):
    member = _member(user.organization, workspace)
    key = _make_key(user.organization, user=member)
    before = key.expires_at
    response = password_sign_in(member, workspace).patch(
        f"{API_KEYS_URL}{key.id}/", {"expires_at": None}, format="json"
    )
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    key.refresh_from_db()
    assert key.expires_at == before
