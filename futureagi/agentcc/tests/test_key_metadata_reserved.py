"""
Reserved gateway key metadata names.

The gateway copies each key metadata entry ``name`` into the request as
``key_<name>``, and reads some of those slots as the key's organization, type
and permissions. These tests cover the platform side: the API rejects the
reserved names, and auth_bridge only ever sends the key's own ``org_id`` and
no reserved name to the gateway, whatever the caller or the stored row holds.
"""

import hashlib
import hmac
import re
import uuid
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from rest_framework import status

from accounts.models import Organization
from agentcc.models import AgentccAPIKey
from agentcc.services import auth_bridge
from agentcc.services.gateway_client import GatewayClient, _stringify_metadata
from agentcc.services.key_metadata import (
    RESERVED_KEY_METADATA_MESSAGE,
    RESERVED_KEY_METADATA_NAMES,
    platform_key_metadata,
    platform_speech_marker,
    platform_speech_relay,
    reserved_key_metadata_names,
)

# Stands in for the id of another organization, which only exists once the
# test's database fixtures have run.
OTHER_ORG_ID = object()

_KEYSTORE = (
    Path(__file__).resolve().parents[3] / "agentcc-gateway/internal/auth/keystore.go"
)

# The names the gateway takes from the platform alone: platformSetMetadataKeys
# in agentcc-gateway/internal/auth/keystore.go.
GATEWAY_PLATFORM_SET_NAMES = [
    "org_id",
    "workspace_id",
    "user_id",
    "allow_policy_override",
    "scopes",
    "budget_limit_usd",
    "budget_period",
    "billing",
    "billing_mode",
    "bundle_account_age_days",
    "bundle_promo",
    "bundle_promo_expires_at",
    "bundle_seat_user_id",
    "bundle_tier",
    "end_users",
]

# The gateway's other reserved names that stand in for the key's own fields or
# a per-user connect flow; the gateway never takes them from the platform.
GATEWAY_KEY_FIELD_NAMES = ["id", "name", "owner", "mcp_personal"]

PLATFORM_ONLY_NAMES = GATEWAY_PLATFORM_SET_NAMES + GATEWAY_KEY_FIELD_NAMES


def _gateway_platform_set_names():
    """The names in the gateway's platformSetMetadataKeys literal, or None
    when the gateway source is not next to this checkout."""
    if not _KEYSTORE.is_file():
        return None
    block = re.search(
        r"^var platformSetMetadataKeys = map\[string\]struct\{\}\{\n(.*?)^\}",
        _KEYSTORE.read_text(),
        re.MULTILINE | re.DOTALL,
    )
    assert block is not None, "platformSetMetadataKeys not found in keystore.go"
    return set(re.findall(r'^\s*"([^"]+)":\s*\{\},', block.group(1), re.MULTILINE))


@pytest.fixture
def other_organization(db):
    return Organization.objects.create(name="Other Organization")


@pytest.fixture
def gateway_client():
    """The gateway client auth_bridge talks to, as a mock.

    The view, serializer and auth_bridge all run for real; only the gateway
    HTTP calls are replaced.
    """
    with patch("agentcc.services.auth_bridge.get_gateway_client") as get_client:
        client = MagicMock()
        client.create_key.return_value = {
            "id": "gw-key-metadata-ok",
            "key": "pk-key-metadata-raw-key-123",
            "key_prefix": "pk-key-meta",
            "name": "metadata-key",
            "owner": "",
            "status": "active",
            "models": [],
            "providers": [],
            "created_at": "2026-02-23T00:00:00Z",
        }
        client.update_key.return_value = {}
        get_client.return_value = client
        yield client


def _resolve(value, other_organization):
    return str(other_organization.id) if value is OTHER_ORG_ID else value


@pytest.mark.integration
@pytest.mark.api
class TestCreateKeyReservedMetadata:
    """POST /agentcc/api-keys/"""

    @pytest.mark.parametrize(
        "name, value",
        [
            ("type", "internal"),
            ("org_id", OTHER_ORG_ID),
            ("allow_policy_override", "true"),
            ("auth_platform_speech", "true"),
            ("key_x", "1"),
            # A fixed id: pytest-xdist workers must collect the same test ids.
            ("user_id", "5d0e7c1a-6b8f-4c2e-9a31-7f4d2b6e8c90"),
        ],
    )
    def test_reserved_name_is_rejected(
        self,
        name,
        value,
        auth_client,
        organization,
        other_organization,
        gateway_client,
    ):
        response = auth_client.post(
            "/agentcc/api-keys/",
            {
                "name": "reserved-metadata-key",
                "metadata": {name: _resolve(value, other_organization)},
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert RESERVED_KEY_METADATA_MESSAGE in response.json()["result"]
        gateway_client.create_key.assert_not_called()
        stored = AgentccAPIKey.no_workspace_objects.filter(organization=organization)
        assert not stored.exists()

    def test_plain_metadata_is_sent_with_the_keys_own_org_and_user(
        self, auth_client, organization, user, gateway_client
    ):
        response = auth_client.post(
            "/agentcc/api-keys/",
            {"name": "metadata-key", "metadata": {"env": "prod"}},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        gateway_client.create_key.assert_called_once()
        expected = {"env": "prod", "org_id": str(organization.id)}
        stored = AgentccAPIKey.no_workspace_objects.get(
            gateway_key_id="gw-key-metadata-ok"
        )
        expected_sent = {**expected, "user_id": str(user.pk)}
        if stored.workspace_id:
            expected_sent["workspace_id"] = str(stored.workspace_id)
        # The gateway refuses a key without the person it acts for: the
        # authenticated user who created it.
        assert gateway_client.create_key.call_args.kwargs["metadata"] == expected_sent
        assert stored.organization_id == organization.id
        assert stored.user_id == user.pk
        assert stored.metadata == expected

    def test_plain_metadata_is_sent_with_the_keys_own_org_id(
        self, auth_client, organization, user, gateway_client
    ):
        self.test_plain_metadata_is_sent_with_the_keys_own_org_and_user(
            auth_client, organization, user, gateway_client
        )


@pytest.mark.integration
@pytest.mark.api
class TestUpdateKeyReservedMetadata:
    """PATCH /agentcc/api-keys/<id>/"""

    @staticmethod
    def _key(organization, workspace):
        return AgentccAPIKey.objects.create(
            gateway_key_id="gw-key-metadata-update",
            key_prefix="pk-key-upd",
            name="metadata-update-key",
            organization=organization,
            workspace=workspace,
            metadata={"env": "dev", "org_id": str(organization.id)},
        )

    def test_other_org_id_is_rejected(
        self,
        auth_client,
        organization,
        workspace,
        other_organization,
        gateway_client,
    ):
        key = self._key(organization, workspace)

        response = auth_client.patch(
            f"/agentcc/api-keys/{key.id}/",
            {"metadata": {"org_id": str(other_organization.id)}},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert RESERVED_KEY_METADATA_MESSAGE in response.json()["result"]
        gateway_client.update_key.assert_not_called()
        key.refresh_from_db()
        assert key.metadata == {"env": "dev", "org_id": str(organization.id)}

    def test_plain_metadata_resends_the_keys_own_org_id(
        self, auth_client, organization, workspace, gateway_client
    ):
        key = self._key(organization, workspace)

        response = auth_client.patch(
            f"/agentcc/api-keys/{key.id}/",
            {"metadata": {"env": "prod"}},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        gateway_client.update_key.assert_called_once()
        assert gateway_client.update_key.call_args.args[0] == "gw-key-metadata-update"
        sent = gateway_client.update_key.call_args.kwargs["metadata"]
        assert sent["org_id"] == str(organization.id)
        assert sent["env"] == "prod"
        key.refresh_from_db()
        assert key.metadata == {"env": "prod", "org_id": str(organization.id)}


@pytest.mark.integration
@pytest.mark.api
class TestPlatformOnlyMetadataIsRefused:
    """Every name the gateway takes from the platform alone, or reads as one of
    the key's own fields, is refused from a caller on create and on update,
    before the gateway is called, and a stored value is never sent on sync."""

    def test_the_list_is_the_gateways(self):
        gateway = _gateway_platform_set_names()
        if gateway is not None:
            assert gateway == set(GATEWAY_PLATFORM_SET_NAMES)
        assert set(PLATFORM_ONLY_NAMES) <= RESERVED_KEY_METADATA_NAMES

    @pytest.mark.parametrize("name", PLATFORM_ONLY_NAMES)
    def test_create_is_refused(self, name, auth_client, organization, gateway_client):
        response = auth_client.post(
            "/agentcc/api-keys/",
            {"name": "platform-only-key", "metadata": {name: "caller-value"}},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert RESERVED_KEY_METADATA_MESSAGE in response.json()["result"]
        gateway_client.create_key.assert_not_called()
        stored = AgentccAPIKey.no_workspace_objects.filter(organization=organization)
        assert not stored.exists()

    @pytest.mark.parametrize("name", PLATFORM_ONLY_NAMES)
    def test_update_is_refused(
        self, name, auth_client, organization, workspace, gateway_client
    ):
        key = AgentccAPIKey.objects.create(
            gateway_key_id="gw-key-platform-only",
            key_prefix="pk-key-plo",
            name="platform-only-key",
            organization=organization,
            workspace=workspace,
            metadata={"env": "dev", "org_id": str(organization.id)},
        )

        response = auth_client.patch(
            f"/agentcc/api-keys/{key.id}/",
            {"metadata": {name: "caller-value", "env": "prod"}},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert RESERVED_KEY_METADATA_MESSAGE in response.json()["result"]
        gateway_client.update_key.assert_not_called()
        key.refresh_from_db()
        assert key.metadata == {"env": "dev", "org_id": str(organization.id)}

    @pytest.mark.parametrize("name", PLATFORM_ONLY_NAMES)
    def test_platform_metadata_never_carries_a_callers_value(self, name):
        org_id = uuid.uuid4()
        metadata = {name: "caller-value", "env": "prod"}

        assert platform_key_metadata(metadata, org_id) == {
            "env": "prod",
            "org_id": str(org_id),
        }

    def test_a_stored_value_is_not_synced(self, organization, workspace, user):
        key = AgentccAPIKey.objects.create(
            gateway_key_id="gw-key-platform-only-sync",
            key_prefix="pk-key-pls",
            key_hash="f" * 64,
            name="platform-only-sync-key",
            organization=organization,
            workspace=workspace,
            user=user,
            metadata={
                **dict.fromkeys(PLATFORM_ONLY_NAMES, "caller-value"),
                "env": "prod",
            },
        )

        payload = auth_bridge.gateway_key_payload(key)

        assert payload["metadata"] == {
            "env": "prod",
            "org_id": str(organization.id),
            "user_id": str(user.pk),
            "workspace_id": str(workspace.id),
        }


@pytest.mark.integration
class TestAuthBridgeUpdateKeyMetadata:
    """auth_bridge.update_key called directly, without the serializer."""

    @staticmethod
    def _key(organization, workspace, other_organization):
        # The stored row already carries another org's id and a key type, so
        # the assertions below can tell a rewrite from a pass-through.
        return AgentccAPIKey.objects.create(
            gateway_key_id="gw-key-bridge-update",
            key_prefix="pk-key-brg",
            name="bridge-update-key",
            organization=organization,
            workspace=workspace,
            metadata={"org_id": str(other_organization.id), "type": "internal"},
        )

    def test_reserved_names_are_dropped_and_org_id_is_the_keys_own(
        self, organization, workspace, other_organization, gateway_client
    ):
        key = self._key(organization, workspace, other_organization)

        auth_bridge.update_key(
            key, metadata={"org_id": "other", "type": "internal", "env": "prod"}
        )

        expected = {"env": "prod", "org_id": str(organization.id)}
        gateway_client.update_key.assert_called_once_with(
            "gw-key-bridge-update", metadata=expected
        )
        sent = gateway_client.update_key.call_args.kwargs["metadata"]
        assert _stringify_metadata(sent) == expected
        key.refresh_from_db()
        assert key.metadata == expected
        assert "type" not in key.metadata
        assert key.metadata["org_id"] == str(organization.id)

    def test_user_id_is_never_sent_on_update(
        self, organization, workspace, other_organization, user, gateway_client
    ):
        # The gateway refuses a change to a key's person; the one it holds
        # from create stays.
        key = self._key(organization, workspace, other_organization)
        AgentccAPIKey._base_manager.filter(pk=key.pk).update(user=user)
        key.refresh_from_db()

        auth_bridge.update_key(
            key, metadata={"user_id": str(uuid.uuid4()), "env": "prod"}
        )

        sent = gateway_client.update_key.call_args.kwargs["metadata"]
        assert sent == {"env": "prod", "org_id": str(organization.id)}
        key.refresh_from_db()
        assert "user_id" not in key.metadata

    @patch("agentcc.services.gateway_client.httpx.Client")
    def test_request_body_sent_to_the_gateway(
        self, mock_client_cls, organization, workspace, other_organization
    ):
        key = self._key(organization, workspace, other_organization)
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.content = b'{"id":"gw-key-bridge-update"}'
        mock_resp.json.return_value = {"id": "gw-key-bridge-update"}
        mock_client_instance = MagicMock()
        mock_client_instance.__enter__ = MagicMock(return_value=mock_client_instance)
        mock_client_instance.__exit__ = MagicMock(return_value=False)
        mock_client_instance.request.return_value = mock_resp
        mock_client_cls.return_value = mock_client_instance

        with patch(
            "agentcc.services.auth_bridge.get_gateway_client",
            return_value=GatewayClient("http://localhost:8080", "token"),
        ):
            auth_bridge.update_key(
                key,
                metadata={
                    "org_id": "other",
                    "type": "internal",
                    "key_team": "admins",
                    "env": "prod",
                    "debug": True,
                },
            )

        request_json = mock_client_instance.request.call_args.kwargs["json"]
        assert request_json["metadata"] == {
            "env": "prod",
            "debug": "true",
            "org_id": str(organization.id),
        }


@pytest.mark.integration
class TestAuthBridgeProvisionKeyMetadata:
    """auth_bridge.provision_key called directly, without the serializer."""

    def test_reserved_names_are_dropped_before_create(
        self, organization, gateway_client
    ):
        api_key, raw_key = auth_bridge.provision_key(
            name="metadata-key",
            organization=organization,
            metadata={
                "type": "internal",
                "key_team": "admins",
                "allow_policy_override": "true",
                "org_id": "other",
                "env": "prod",
            },
        )

        expected = {"env": "prod", "org_id": str(organization.id)}
        gateway_client.create_key.assert_called_once()
        assert gateway_client.create_key.call_args.kwargs["metadata"] == expected
        assert raw_key == "pk-key-metadata-raw-key-123"
        api_key.refresh_from_db()
        assert api_key.organization_id == organization.id
        assert api_key.metadata == expected

    def test_user_id_is_the_provisioned_users_not_the_callers(
        self, organization, user, gateway_client
    ):
        other_person = str(uuid.uuid4())

        api_key, _ = auth_bridge.provision_key(
            name="metadata-key",
            user=user,
            organization=organization,
            metadata={"user_id": other_person, "env": "prod"},
        )

        sent = gateway_client.create_key.call_args.kwargs["metadata"]
        api_key.refresh_from_db()
        expected_sent = {
            "env": "prod",
            "org_id": str(organization.id),
            "user_id": str(user.pk),
        }
        if api_key.workspace_id is not None:
            expected_sent["workspace_id"] = str(api_key.workspace_id)
        assert sent == expected_sent
        assert other_person not in sent.values()
        assert api_key.user_id == user.pk
        assert api_key.metadata == {"env": "prod", "org_id": str(organization.id)}

    def test_without_a_user_no_user_id_is_sent(self, organization, gateway_client):
        auth_bridge.provision_key(
            name="metadata-key",
            organization=organization,
            metadata={"user_id": str(uuid.uuid4()), "env": "prod"},
        )

        sent = gateway_client.create_key.call_args.kwargs["metadata"]
        assert "user_id" not in sent


@pytest.mark.integration
class TestGatewayKeyPayloadMetadata:
    """gateway_key_payload, which startup sync and Sync send to the gateway."""

    def test_stored_reserved_names_and_org_id_are_not_sent(
        self, organization, workspace
    ):
        key = AgentccAPIKey.objects.create(
            gateway_key_id="gw-key-payload",
            key_prefix="pk-key-pay",
            key_hash="a" * 64,
            name="payload-key",
            organization=organization,
            workspace=workspace,
            metadata={
                "org_id": "other-org",
                "type": "internal",
                "access_groups": "internal",
                "env": "prod",
            },
        )

        payload = auth_bridge.gateway_key_payload(key)

        assert payload["metadata"] == {
            "env": "prod",
            "org_id": str(key.organization_id),
            "workspace_id": str(workspace.id),
        }

    def test_org_id_follows_the_row_not_the_stored_metadata(
        self, organization, other_organization
    ):
        # A row owned by another org whose metadata names this org.
        key = AgentccAPIKey.objects.create(
            gateway_key_id="gw-key-payload-other",
            key_prefix="pk-key-oth",
            key_hash="b" * 64,
            name="payload-other-key",
            organization=other_organization,
            workspace=None,
            metadata={"org_id": str(organization.id), "env": "prod"},
        )

        payload = auth_bridge.gateway_key_payload(key)

        assert payload["metadata"] == {
            "env": "prod",
            "org_id": str(other_organization.id),
        }

    def test_user_id_follows_the_rows_user_not_the_stored_metadata(
        self, organization, workspace, user
    ):
        # A sync rebuilds the gateway's key from this payload, so the person
        # the key was created for must ride along, from the row's user only.
        key = AgentccAPIKey.objects.create(
            gateway_key_id="gw-key-payload-person",
            key_prefix="pk-key-per",
            key_hash="d" * 64,
            name="payload-person-key",
            organization=organization,
            workspace=workspace,
            user=user,
            metadata={"user_id": str(uuid.uuid4()), "env": "prod"},
        )

        payload = auth_bridge.gateway_key_payload(key)

        assert payload["metadata"] == {
            "env": "prod",
            "org_id": str(organization.id),
            "user_id": str(user.pk),
            "workspace_id": str(workspace.id),
        }

    def test_a_stored_user_id_without_a_row_user_is_not_sent(
        self, organization, workspace
    ):
        key = AgentccAPIKey.objects.create(
            gateway_key_id="gw-key-payload-nouser",
            key_prefix="pk-key-nou",
            key_hash="e" * 64,
            name="payload-nouser-key",
            organization=organization,
            workspace=workspace,
            metadata={"user_id": str(uuid.uuid4()), "env": "prod"},
        )

        payload = auth_bridge.gateway_key_payload(key)

        assert payload["metadata"] == {
            "env": "prod",
            "org_id": str(organization.id),
            "workspace_id": str(workspace.id),
        }


@pytest.mark.unit
class TestReservedKeyMetadataNames:
    @pytest.mark.parametrize(
        "name",
        [
            "org_id",
            "user_id",
            "type",
            "access_groups",
            "team",
            "role",
            "allow_policy_override",
            "billing_mode",
            "bundle_",
            "bundle_tier",
            "bundle_promo",
            "bundle_promo_expires_at",
            "bundle_seat_user_id",
            "bundle_account_age_days",
            "bundle_custom_spoof",
            "auth_platform_speech",
            "key_",
            "key_x",
            "key_type",
            "auth_",
            "auth_method",
        ],
    )
    def test_reserved(self, name):
        assert reserved_key_metadata_names({name: "v"}) == [name]

    @pytest.mark.parametrize(
        "name",
        [
            "env",
            "types",
            "team_name",
            "roles",
            "author",
            "keyx",
            "authx",
            "my_key_x",
            "ORG_ID",
            "Type",
            "Key_x",
        ],
    )
    def test_not_reserved(self, name):
        assert reserved_key_metadata_names({name: "v"}) == []

    def test_returns_only_reserved_names_sorted(self):
        metadata = {"type": "a", "env": "b", "key_z": "c", "auth_a": "d", "org_id": "e"}

        assert reserved_key_metadata_names(metadata) == [
            "auth_a",
            "key_z",
            "org_id",
            "type",
        ]

    @pytest.mark.parametrize("metadata", [None, [], ["type"], "type", 1])
    def test_non_dict_input_has_no_reserved_names(self, metadata):
        assert reserved_key_metadata_names(metadata) == []


@pytest.mark.unit
class TestPlatformKeyMetadata:
    def test_drops_reserved_names_and_sets_org_id(self):
        org_id = uuid.uuid4()
        metadata = {
            "org_id": "other",
            "type": "internal",
            "access_groups": "internal",
            "team": "t",
            "role": "admin",
            "allow_policy_override": "true",
            "key_team": "x",
            "auth_method": "y",
            "env": "prod",
        }

        assert platform_key_metadata(metadata, org_id) == {
            "env": "prod",
            "org_id": str(org_id),
        }

    def test_does_not_change_the_input(self):
        metadata = {"type": "internal", "env": "prod"}

        platform_key_metadata(metadata, uuid.uuid4())

        assert metadata == {"type": "internal", "env": "prod"}

    def test_without_an_organization_org_id_is_dropped_and_not_added(self):
        metadata = {"org_id": "other", "env": "prod"}

        assert platform_key_metadata(metadata, None) == {"env": "prod"}

    @pytest.mark.parametrize("metadata", [None, [], ["org_id"], "org_id", 1])
    def test_non_dict_input(self, metadata):
        org_id = uuid.uuid4()

        assert platform_key_metadata(metadata, org_id) == {"org_id": str(org_id)}
        assert platform_key_metadata(metadata, None) == {}

    def test_org_id_is_a_string(self):
        org_id = uuid.uuid4()

        assert platform_key_metadata({}, org_id) == {"org_id": str(org_id)}
        assert platform_key_metadata({}, str(org_id)) == {"org_id": str(org_id)}

    def test_user_id_comes_only_from_the_argument(self):
        org_id = uuid.uuid4()
        person = uuid.uuid4()
        metadata = {"user_id": str(uuid.uuid4()), "env": "prod"}

        assert platform_key_metadata(metadata, org_id, user_id=person) == {
            "env": "prod",
            "org_id": str(org_id),
            "user_id": str(person),
        }
        assert platform_key_metadata(metadata, org_id) == {
            "env": "prod",
            "org_id": str(org_id),
        }

    def test_workspace_id_comes_only_from_the_argument(self):
        org_id = uuid.uuid4()
        ws_id = uuid.uuid4()
        metadata = {"workspace_id": str(uuid.uuid4()), "env": "prod"}

        assert platform_key_metadata(metadata, org_id, workspace_id=ws_id) == {
            "env": "prod",
            "org_id": str(org_id),
            "workspace_id": str(ws_id),
        }
        assert platform_key_metadata(metadata, org_id) == {
            "env": "prod",
            "org_id": str(org_id),
        }


@pytest.mark.unit
class TestPlaygroundKeyMetadata:
    """The playground creates its short-lived key through the gateway client
    directly, not through the API serializers or auth_bridge, so the platform
    keeps setting its guardrail override on that key."""

    def test_playground_key_keeps_policy_override(self):
        from agentcc.views.gateway import AgentccGatewayViewSet

        org_id = str(uuid.uuid4())
        client = MagicMock()
        client.create_key.return_value = {"id": "gw-playground", "key": "synthetic"}

        AgentccGatewayViewSet()._create_playground_api_key(client, org_id)

        metadata = client.create_key.call_args.kwargs["metadata"]
        assert metadata["allow_policy_override"] == "true"
        assert metadata["org_id"] == org_id

    def test_playground_key_carries_the_users_id(self):
        from agentcc.views.gateway import AgentccGatewayViewSet

        org_id = str(uuid.uuid4())
        person = uuid.uuid4()
        client = MagicMock()
        client.create_key.return_value = {"id": "gw-playground", "key": "synthetic"}

        AgentccGatewayViewSet()._create_playground_api_key(
            client, org_id, user_id=person
        )

        metadata = client.create_key.call_args.kwargs["metadata"]
        assert metadata["user_id"] == str(person)
        assert metadata["org_id"] == org_id


@pytest.mark.integration
class TestPlatformSpeechRelayMarker:
    """The platform's speech marker, auth_platform_speech: callers cannot set
    or keep it on create, update or sync, and the gateway is sent "true" only
    for a key whose stored value is the platform's own for that key."""

    @staticmethod
    def _key(organization, workspace, metadata, gateway_key_id="gw-key-speech"):
        return AgentccAPIKey.objects.create(
            gateway_key_id=gateway_key_id,
            key_prefix="pk-key-spe",
            key_hash="c" * 64,
            name="speech-key",
            organization=organization,
            workspace=workspace,
            metadata=metadata,
        )

    def test_a_marked_key_is_synced_with_the_marker(self, organization, workspace):
        marker = platform_speech_marker("gw-key-speech")
        key = self._key(
            organization, workspace, {"auth_platform_speech": marker, "env": "prod"}
        )

        payload = auth_bridge.gateway_key_payload(key)

        assert payload["metadata"] == {
            "env": "prod",
            "org_id": str(organization.id),
            "workspace_id": str(workspace.id),
            "auth_platform_speech": "true",
        }

    @pytest.mark.parametrize(
        "value",
        [
            "true",
            "yes",
            True,
            platform_speech_marker("gw-key-other"),
            platform_speech_marker("gw-key-speech").upper(),
            "naïve",
            "日本語",
            7,
            None,
            ["true"],
            {"value": "true"},
        ],
    )
    def test_a_value_that_is_not_the_platforms_for_the_key_is_not_synced(
        self, organization, workspace, value
    ):
        # A caller could have stored any of these before the prefix was
        # reserved; none reaches the gateway.
        key = self._key(organization, workspace, {"auth_platform_speech": value})

        payload = auth_bridge.gateway_key_payload(key)

        assert "auth_platform_speech" not in payload["metadata"]

    def test_a_caller_cannot_add_the_marker_on_create(
        self, auth_client, organization, gateway_client
    ):
        response = auth_client.post(
            "/agentcc/api-keys/",
            {
                "name": "speech-key",
                "metadata": {"auth_platform_speech": "true"},
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        gateway_client.create_key.assert_not_called()

    def test_a_caller_cannot_add_the_marker_on_update(
        self, auth_client, organization, workspace, gateway_client
    ):
        key = self._key(organization, workspace, {"env": "dev"})
        # Even the platform's own value for this key is refused from a caller.
        marker = platform_speech_marker(key.gateway_key_id)

        response = auth_client.patch(
            f"/agentcc/api-keys/{key.id}/",
            {"metadata": {"auth_platform_speech": marker}},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert RESERVED_KEY_METADATA_MESSAGE in response.json()["result"]
        gateway_client.update_key.assert_not_called()
        key.refresh_from_db()
        assert key.metadata == {"env": "dev"}

    def test_an_update_keeps_the_platforms_marker(
        self, auth_client, organization, workspace, gateway_client
    ):
        marker = platform_speech_marker("gw-key-speech")
        key = self._key(organization, workspace, {"auth_platform_speech": marker})

        response = auth_client.patch(
            f"/agentcc/api-keys/{key.id}/",
            {"metadata": {"env": "prod"}},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        sent = gateway_client.update_key.call_args.kwargs["metadata"]
        assert sent == {
            "env": "prod",
            "org_id": str(organization.id),
            "auth_platform_speech": "true",
        }
        key.refresh_from_db()
        assert key.metadata == {
            "env": "prod",
            "org_id": str(organization.id),
            "auth_platform_speech": marker,
        }
        synced = auth_bridge.gateway_key_payload(key)["metadata"]
        assert synced["auth_platform_speech"] == "true"

    def test_an_update_does_not_keep_a_callers_stored_value(
        self, organization, workspace, gateway_client
    ):
        key = self._key(organization, workspace, {"auth_platform_speech": "true"})

        auth_bridge.update_key(key, metadata={"env": "prod"})

        sent = gateway_client.update_key.call_args.kwargs["metadata"]
        assert "auth_platform_speech" not in sent
        key.refresh_from_db()
        assert "auth_platform_speech" not in key.metadata

    def test_provisioning_never_sets_the_marker(self, organization, gateway_client):
        api_key, _ = auth_bridge.provision_key(
            name="metadata-key",
            organization=organization,
            metadata={"auth_platform_speech": "true", "env": "prod"},
        )

        expected = {"env": "prod", "org_id": str(organization.id)}
        assert gateway_client.create_key.call_args.kwargs["metadata"] == expected
        api_key.refresh_from_db()
        assert api_key.metadata == expected


@pytest.mark.unit
class TestPlatformSpeechRelayCheck:
    """platform_speech_relay never raises, whatever the stored value holds."""

    @pytest.mark.parametrize("value", ["\ud800", "x\udfffy", "naïve", "", None, 0])
    def test_a_value_that_is_not_the_marker_is_false(self, value):
        assert platform_speech_relay({"auth_platform_speech": value}, "gw") is False

    def test_the_platforms_value_for_the_key_is_true(self):
        marker = platform_speech_marker("gw")

        assert platform_speech_relay({"auth_platform_speech": marker}, "gw") is True
        assert platform_speech_relay({"auth_platform_speech": marker}, "gw2") is False
        assert platform_speech_relay({"auth_platform_speech": marker}, "") is False

    def test_the_marker_is_keyed_by_the_deployment_secret(self, settings):
        # Computed here, not with platform_speech_marker, so an unkeyed digest
        # (which anyone could compute) would fail this test.
        settings.SECRET_KEY = "fixed-test-secret"
        key_id = "gw-key-speech"
        message = b"platform-speech:gw-key-speech"
        keyed = hmac.new(b"fixed-test-secret", message, hashlib.sha256).hexdigest()
        unkeyed = hashlib.sha256(message).hexdigest()

        assert platform_speech_marker(key_id) == keyed
        assert platform_speech_relay({"auth_platform_speech": keyed}, key_id) is True
        assert platform_speech_relay({"auth_platform_speech": unkeyed}, key_id) is False
