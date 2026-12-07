"""MCP server and A2A agent credentials in the gateway org config.

Reads show each stored credential as the placeholder. A save that sends the
placeholder back keeps the value stored at the same place, unless the save
also changes where the credential is sent, and the gateway still receives the
stored values. Every member of the organization reads the placeholder.
Provider lookups by name stay within the request's workspace and the
organization-level providers.
"""

import json
import uuid
from unittest.mock import MagicMock, patch

import pytest
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.models.provider_credential import AgentccProviderCredential
from agentcc.serializers.org_config import AgentccOrgConfigSerializer
from agentcc.services.config_push import _build_payload
from agentcc.services.org_config_secrets import (
    OrgConfigSecretMissing,
    OrgConfigSecretTargetChanged,
    mask_org_config_secrets,
    restore_org_config_secrets,
)
from agentcc.services.outbound_settings import ENCRYPTED_SENTINEL
from agentcc.views.gateway import AgentccGatewayViewSet
from conftest import WorkspaceAwareAPIClient
from integrations.services.credentials import CredentialManager
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context

MCP_TOKEN = "test-mcp-token-1"
MCP_NEW_TOKEN = "test-mcp-token-2"
MCP_KEY = "test-mcp-key-1"
A2A_TOKEN = "test-a2a-token-1"
PROVIDER_KEY = "test-provider-key-1"
EXTRA_CONFIG_SECRET = "test-extra-config-secret-1"
STORED_VALUES = (MCP_TOKEN, MCP_KEY, A2A_TOKEN)
ELSEWHERE_URL = "http://mcp/elsewhere"
_ENTRIES = {"mcp": "servers", "a2a": "agents"}

GATEWAY_CONFIG = "/agentcc/gateways/default/config/"
UPDATE_CONFIG = "/agentcc/gateways/default/update-config/"
UPDATE_MCP_SERVER = "/agentcc/gateways/default/update-mcp-server/"
UPDATE_PROVIDER = "/agentcc/gateways/default/update-provider/"
REMOVE_PROVIDER = "/agentcc/gateways/default/remove-provider/"
ORG_CONFIGS = "/agentcc/org-configs/"

ROLES = {
    "admin": (
        Level.ADMIN,
        OrganizationRoles.ADMIN,
        Level.WORKSPACE_ADMIN,
        OrganizationRoles.WORKSPACE_ADMIN,
    ),
    "member": (
        Level.MEMBER,
        OrganizationRoles.MEMBER,
        Level.WORKSPACE_MEMBER,
        OrganizationRoles.WORKSPACE_MEMBER,
    ),
    "viewer": (
        Level.VIEWER,
        OrganizationRoles.MEMBER_VIEW_ONLY,
        Level.WORKSPACE_VIEWER,
        OrganizationRoles.WORKSPACE_VIEWER,
    ),
}


def _mcp(token=MCP_TOKEN):
    return {
        "enabled": True,
        "servers": {
            "server-a": {
                "url": "http://mcp/server-a",
                "transport": "http",
                "auth": {"type": "bearer", "token": token},
            },
            "server-b": {
                "url": "http://mcp/server-b",
                "transport": "http",
                "auth": {"type": "api_key", "header": "X-API-Key", "key": MCP_KEY},
            },
            "server-c": {
                "url": "http://mcp/server-c",
                "transport": "http",
                "auth": {"type": "none", "token": ""},
            },
        },
    }


def _a2a():
    return {
        "enabled": True,
        "agents": {
            "agent-a": {
                "url": "http://a2a/agent-a",
                "auth": {
                    "type": "bearer",
                    "token": A2A_TOKEN,
                    "header": "Authorization",
                },
            },
        },
    }


def _bearer(token):
    return {"type": "bearer", "token": token}


def _token(entry):
    return entry["auth"]["token"]


def _config(organization, version=1, is_active=True, mcp_token=MCP_TOKEN):
    return AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=version,
        is_active=is_active,
        mcp=_mcp(mcp_token),
        a2a=_a2a(),
    )


def _active(organization):
    return AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True, deleted=False
    )


def _versions(organization):
    return AgentccOrgConfig.no_workspace_objects.filter(
        organization=organization, deleted=False
    ).count()


def _org_user(organization, role, workspace=None):
    level, org_role, workspace_level, workspace_role = ROLES[role]
    user = User.objects.create_user(
        email=f"mask-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="mask",
        organization=organization,
        organization_role=org_role,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=user,
        organization=organization,
        defaults={"role": org_role, "level": level, "is_active": True},
    )
    if workspace is not None:
        WorkspaceMembership.no_workspace_objects.update_or_create(
            user=user,
            workspace=workspace,
            defaults={
                "role": workspace_role,
                "level": workspace_level,
                "organization_membership": membership,
                "is_active": True,
            },
        )
    return user


def _client(user, workspace):
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    client.set_workspace(workspace)
    return client


def _body(response):
    return response.content.decode()


@pytest.fixture
def role_client(organization, workspace):
    def make(role):
        return _client(_org_user(organization, role, workspace), workspace)

    return make


@pytest.fixture
def healthy_gateway():
    with patch("agentcc.views.gateway.get_gateway_client") as get_client:
        client = MagicMock()
        client.health_check.return_value = {"status": "ok"}
        get_client.return_value = client
        yield client


@pytest.fixture
def gateway_push():
    with patch("agentcc.views.gateway.push_org_config", return_value=True) as push:
        yield push


@pytest.fixture
def org_config_push():
    with patch(
        "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway",
        return_value=True,
    ) as push:
        yield push


@pytest.fixture
def provider_push():
    with patch(
        "agentcc.views.gateway.AgentccGatewayViewSet._push_current_config",
        return_value=True,
    ) as push:
        yield push


# ---------------------------------------------------------------------------
# Serializer and helpers
# ---------------------------------------------------------------------------


@pytest.mark.integration
class TestSerializerShowsThePlaceholder:
    def test_mcp_and_a2a_credentials_read_as_the_placeholder(self, organization):
        config = _config(organization)

        data = AgentccOrgConfigSerializer(config).data

        servers = data["mcp"]["servers"]
        assert servers["server-a"] == {
            "url": "http://mcp/server-a",
            "transport": "http",
            "auth": {"type": "bearer", "token": ENCRYPTED_SENTINEL},
        }
        assert servers["server-b"]["auth"] == {
            "type": "api_key",
            "header": "X-API-Key",
            "key": ENCRYPTED_SENTINEL,
        }
        # An empty token is shown as it is.
        assert servers["server-c"]["auth"] == {"type": "none", "token": ""}
        assert data["mcp"]["enabled"] is True
        assert data["a2a"]["agents"]["agent-a"] == {
            "url": "http://a2a/agent-a",
            "auth": {
                "type": "bearer",
                "token": ENCRYPTED_SENTINEL,
                "header": "Authorization",
            },
        }
        assert data["a2a"]["enabled"] is True

    def test_the_model_instance_keeps_the_stored_values(self, organization):
        config = _config(organization)

        data = AgentccOrgConfigSerializer(config).data

        assert _token(data["mcp"]["servers"]["server-a"]) == ENCRYPTED_SENTINEL
        assert config.mcp == _mcp()
        assert config.a2a == _a2a()
        config.refresh_from_db()
        assert config.mcp == _mcp()
        assert config.a2a == _a2a()


class TestMaskAndRestoreHelpers:
    def test_mask_leaves_a_section_without_entries_as_it_is(self):
        assert mask_org_config_secrets("mcp", None) is None
        assert mask_org_config_secrets("mcp", {}) == {}
        assert mask_org_config_secrets("a2a", {"enabled": False}) == {"enabled": False}

    def test_mask_covers_nested_secret_names_and_lists(self):
        section = {
            "servers": {
                "server-a": {
                    "url": "http://mcp/server-a",
                    "headers": {"Authorization": "test-header-value-1"},
                    "api_keys": ["test-list-value-1"],
                },
            },
        }

        masked = mask_org_config_secrets("mcp", section)

        server = masked["servers"]["server-a"]
        assert server["url"] == "http://mcp/server-a"
        assert server["headers"] == {"Authorization": ENCRYPTED_SENTINEL}
        assert server["api_keys"] == [ENCRYPTED_SENTINEL]
        assert section["servers"]["server-a"]["api_keys"] == ["test-list-value-1"]

    def test_mask_reads_entry_ids_as_ids(self):
        # An entry id that reads like a secret name is an id, not a key.
        section = {"servers": {"token": "http://mcp/token"}}

        assert mask_org_config_secrets("mcp", section) == section

    def test_restore_round_trips_every_masked_value(self):
        stored = _mcp()

        restored = restore_org_config_secrets(
            "mcp", mask_org_config_secrets("mcp", stored), stored
        )

        assert restored == stored

    def test_restore_with_nothing_stored_names_the_entry_only(self):
        incoming = {
            "servers": {
                "server-new": {"auth": _bearer(ENCRYPTED_SENTINEL)},
            },
        }

        with pytest.raises(OrgConfigSecretMissing) as raised:
            restore_org_config_secrets("mcp", incoming, _mcp())

        message = str(raised.value)
        assert "server-new" in message
        assert "mcp" in message
        for value in STORED_VALUES:
            assert value not in message

    def test_restore_refuses_a_placeholder_over_an_empty_stored_value(self):
        server = _mcp()["servers"]["server-c"]
        server["auth"]["token"] = ENCRYPTED_SENTINEL
        incoming = {"servers": {"server-c": server}}

        with pytest.raises(OrgConfigSecretMissing) as raised:
            restore_org_config_secrets("mcp", incoming, _mcp())

        assert not isinstance(raised.value, OrgConfigSecretTargetChanged)

    @pytest.mark.parametrize(
        ("section", "entry_id", "path", "changed"),
        [
            ("mcp", "server-a", ("url",), "http://mcp/elsewhere"),
            ("mcp", "server-a", ("transport",), "stdio"),
            ("mcp", "server-a", ("command",), "test-command"),
            ("mcp", "server-a", ("args",), ["--test-arg"]),
            ("mcp", "server-a", ("auth", "type"), "api_key"),
            ("mcp", "server-b", ("auth", "header"), "X-Other-Key"),
            ("a2a", "agent-a", ("url",), "http://a2a/elsewhere"),
            ("a2a", "agent-a", ("auth", "type"), "api_key"),
            ("a2a", "agent-a", ("auth", "header"), "X-Other-Header"),
        ],
    )
    def test_restore_refuses_a_placeholder_when_the_target_changes(
        self, section, entry_id, path, changed
    ):
        stored = _mcp() if section == "mcp" else _a2a()
        incoming = mask_org_config_secrets(section, stored)
        entry = incoming[_ENTRIES[section]][entry_id]
        for key in path[:-1]:
            entry = entry[key]
        entry[path[-1]] = changed

        with pytest.raises(OrgConfigSecretTargetChanged) as raised:
            restore_org_config_secrets(section, incoming, stored)

        message = str(raised.value)
        assert entry_id in message
        assert "address or auth settings" in message
        for value in STORED_VALUES:
            assert value not in message

    def test_restore_keeps_the_placeholder_when_other_fields_change(self):
        stored = _mcp()
        incoming = mask_org_config_secrets("mcp", stored)
        incoming["servers"]["server-a"]["tools_cache_ttl"] = "30s"
        agents = mask_org_config_secrets("a2a", _a2a())
        agents["agents"]["agent-a"]["description"] = "Updated agent"

        restored = restore_org_config_secrets("mcp", incoming, stored)
        restored_agents = restore_org_config_secrets("a2a", agents, _a2a())

        assert _token(restored["servers"]["server-a"]) == MCP_TOKEN
        assert restored["servers"]["server-a"]["tools_cache_ttl"] == "30s"
        assert _token(restored_agents["agents"]["agent-a"]) == A2A_TOKEN

    def test_restore_reads_empty_target_fields_as_their_defaults(self):
        # No auth type is "none", and an empty header is no header.
        stored = {
            "agents": {
                "agent-a": {"url": "http://a2a/agent-a", "auth": {"token": A2A_TOKEN}},
            },
        }
        incoming = {
            "agents": {
                "agent-a": {
                    "url": "http://a2a/agent-a",
                    "auth": {
                        "type": "none",
                        "header": "",
                        "token": ENCRYPTED_SENTINEL,
                    },
                },
            },
        }

        restored = restore_org_config_secrets("a2a", incoming, stored)

        assert _token(restored["agents"]["agent-a"]) == A2A_TOKEN

    def test_restore_takes_a_new_credential_with_a_new_target(self):
        stored = _mcp()
        incoming = mask_org_config_secrets("mcp", stored)
        incoming["servers"]["server-a"]["url"] = "http://mcp/elsewhere"
        incoming["servers"]["server-a"]["auth"]["token"] = MCP_NEW_TOKEN

        restored = restore_org_config_secrets("mcp", incoming, stored)

        assert restored["servers"]["server-a"]["url"] == "http://mcp/elsewhere"
        assert _token(restored["servers"]["server-a"]) == MCP_NEW_TOKEN


# ---------------------------------------------------------------------------
# Reads: every member of the organization gets the placeholder
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.api
class TestGatewayConfigRead:
    @pytest.mark.parametrize("role", ["admin", "member", "viewer"])
    def test_every_role_reads_the_placeholder(
        self, organization, role_client, healthy_gateway, role
    ):
        _config(organization)

        response = role_client(role).get(GATEWAY_CONFIG)

        assert response.status_code == 200, response.data
        result = response.data["result"]
        servers = result["mcp"]["servers"]
        assert servers["server-a"]["auth"]["token"] == ENCRYPTED_SENTINEL
        assert servers["server-b"]["auth"]["key"] == ENCRYPTED_SENTINEL
        assert servers["server-b"]["auth"]["header"] == "X-API-Key"
        agent = result["a2a"]["agents"]["agent-a"]
        assert agent["auth"]["token"] == ENCRYPTED_SENTINEL
        assert agent["url"] == "http://a2a/agent-a"
        body = _body(response)
        for value in STORED_VALUES:
            assert value not in body

    def test_owner_reads_the_placeholder(
        self, organization, auth_client, healthy_gateway
    ):
        _config(organization)

        response = auth_client.get(GATEWAY_CONFIG)

        assert response.status_code == 200, response.data
        body = _body(response)
        for value in STORED_VALUES:
            assert value not in body


@pytest.mark.integration
@pytest.mark.api
class TestOrgConfigRead:
    @pytest.mark.parametrize("role", ["admin", "member", "viewer"])
    def test_every_role_reads_the_placeholder(self, organization, role_client, role):
        older = _config(organization, version=1, is_active=False)
        config = _config(organization, version=2)
        client = role_client(role)

        listed = client.get(ORG_CONFIGS)
        retrieved = client.get(f"{ORG_CONFIGS}{config.id}/")
        active = client.get(f"{ORG_CONFIGS}active/")
        diff = client.get(f"{ORG_CONFIGS}{config.id}/diff/?compare_to={older.id}")

        for response in (listed, retrieved, active, diff):
            assert response.status_code == 200, response.data
            body = _body(response)
            for value in STORED_VALUES:
                assert value not in body
        for row in listed.data["result"]:
            assert _token(row["mcp"]["servers"]["server-a"]) == ENCRYPTED_SENTINEL
        shown = retrieved.data["result"]
        assert _token(shown["a2a"]["agents"]["agent-a"]) == ENCRYPTED_SENTINEL
        shown = active.data["result"]
        assert _token(shown["mcp"]["servers"]["server-a"]) == ENCRYPTED_SENTINEL

    def test_diff_holds_no_stored_credential(self, organization, auth_client):
        older = _config(organization, version=1, is_active=False)
        config = _config(organization, version=2, mcp_token=MCP_NEW_TOKEN)

        response = auth_client.get(
            f"{ORG_CONFIGS}{config.id}/diff/?compare_to={older.id}"
        )

        assert response.status_code == 200, response.data
        body = _body(response)
        for value in (*STORED_VALUES, MCP_NEW_TOKEN):
            assert value not in body
        assert response.data["result"]["from_version"] == 1
        assert response.data["result"]["to_version"] == 2

    def test_diff_shows_the_placeholder_on_both_sides_of_a_changed_agent(
        self, organization, auth_client
    ):
        older = _config(organization, version=1, is_active=False)
        moved = _a2a()
        moved["agents"]["agent-a"]["url"] = "http://a2a/agent-moved"
        moved["agents"]["agent-a"]["auth"]["token"] = "test-a2a-token-2"
        config = AgentccOrgConfig.no_workspace_objects.create(
            organization=organization, version=2, is_active=True, mcp=_mcp(), a2a=moved
        )

        response = auth_client.get(
            f"{ORG_CONFIGS}{config.id}/diff/?compare_to={older.id}"
        )

        assert response.status_code == 200, response.data
        agents = response.data["result"]["a2a"]["changed"]["agents"]
        assert agents["old"]["agent-a"]["url"] == "http://a2a/agent-a"
        assert agents["new"]["agent-a"]["url"] == "http://a2a/agent-moved"
        assert _token(agents["old"]["agent-a"]) == ENCRYPTED_SENTINEL
        assert _token(agents["new"]["agent-a"]) == ENCRYPTED_SENTINEL
        body = _body(response)
        assert A2A_TOKEN not in body
        assert "test-a2a-token-2" not in body


# ---------------------------------------------------------------------------
# Saves: the placeholder keeps the stored value
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.api
class TestUpdateMcpServer:
    def _post(self, client, server_id, auth, **fields):
        config = {
            "url": f"http://mcp/{server_id}",
            "transport": "http",
            "auth": auth,
            **fields,
        }
        return client.post(
            UPDATE_MCP_SERVER,
            {"server_id": server_id, "config": config},
            format="json",
        )

    def _assert_unchanged(self, organization, before, gateway_push):
        active = _active(organization)
        assert active.pk == before.pk
        assert active.mcp == _mcp()
        assert _versions(organization) == 1
        gateway_push.assert_not_called()

    def test_placeholder_keeps_the_stored_token(
        self, organization, auth_client, gateway_push
    ):
        _config(organization)

        response = self._post(auth_client, "server-a", _bearer(ENCRYPTED_SENTINEL))

        assert response.status_code == 200, response.data
        active = _active(organization)
        assert active.version == 2
        assert active.mcp["servers"]["server-a"]["auth"]["token"] == MCP_TOKEN
        assert active.mcp["servers"]["server-b"] == _mcp()["servers"]["server-b"]
        # The gateway receives the stored token.
        pushed = gateway_push.call_args.args[1]
        assert pushed.mcp["servers"]["server-a"]["auth"]["token"] == MCP_TOKEN

    def test_new_token_is_stored(self, organization, auth_client, gateway_push):
        _config(organization)

        response = self._post(auth_client, "server-a", _bearer(MCP_NEW_TOKEN))

        assert response.status_code == 200, response.data
        active = _active(organization)
        assert active.mcp["servers"]["server-a"]["auth"]["token"] == MCP_NEW_TOKEN

    @pytest.mark.parametrize(
        ("server_id", "auth"),
        [
            ("server-new", _bearer(ENCRYPTED_SENTINEL)),
            ("server-c", {"type": "none", "token": ENCRYPTED_SENTINEL}),
        ],
    )
    def test_placeholder_with_nothing_stored_is_refused(
        self, organization, auth_client, gateway_push, server_id, auth
    ):
        before = _config(organization)

        response = self._post(auth_client, server_id, auth)

        assert response.status_code == 400
        assert server_id in json.dumps(response.data)
        self._assert_unchanged(organization, before, gateway_push)

    def test_changed_url_with_the_placeholder_is_refused(
        self, organization, auth_client, gateway_push
    ):
        before = _config(organization)

        response = self._post(
            auth_client,
            "server-a",
            _bearer(ENCRYPTED_SENTINEL),
            url=ELSEWHERE_URL,
        )

        assert response.status_code == 400
        assert "server-a" in json.dumps(response.data)
        # The stored url and token both stay as they were.
        self._assert_unchanged(organization, before, gateway_push)

    def test_changed_url_with_a_new_token_is_saved(
        self, organization, auth_client, gateway_push
    ):
        _config(organization)

        response = self._post(
            auth_client,
            "server-a",
            _bearer(MCP_NEW_TOKEN),
            url=ELSEWHERE_URL,
        )

        assert response.status_code == 200, response.data
        server = _active(organization).mcp["servers"]["server-a"]
        assert server["url"] == ELSEWHERE_URL
        assert _token(server) == MCP_NEW_TOKEN

    def test_changed_cache_ttl_with_the_placeholder_keeps_the_stored_token(
        self, organization, auth_client, gateway_push
    ):
        _config(organization)

        response = self._post(
            auth_client,
            "server-a",
            _bearer(ENCRYPTED_SENTINEL),
            tools_cache_ttl="30s",
        )

        assert response.status_code == 200, response.data
        server = _active(organization).mcp["servers"]["server-a"]
        assert server["tools_cache_ttl"] == "30s"
        assert _token(server) == MCP_TOKEN

    def test_changed_auth_header_with_the_placeholder_key_is_refused(
        self, organization, auth_client, gateway_push
    ):
        before = _config(organization)
        auth = {
            "type": "api_key",
            "header": "X-Other-Key",
            "key": ENCRYPTED_SENTINEL,
        }

        response = self._post(auth_client, "server-b", auth)

        assert response.status_code == 400
        assert "server-b" in json.dumps(response.data)
        self._assert_unchanged(organization, before, gateway_push)

    def test_http_transport_over_none_stored_keeps_the_stored_token(
        self, organization, auth_client, gateway_push
    ):
        # The gateway calls a server with no transport over HTTP, so sending
        # "http" for it is not a change.
        config = _config(organization)
        del config.mcp["servers"]["server-a"]["transport"]
        config.save(update_fields=["mcp"])

        response = self._post(auth_client, "server-a", _bearer(ENCRYPTED_SENTINEL))

        assert response.status_code == 200, response.data
        server = _active(organization).mcp["servers"]["server-a"]
        assert server["transport"] == "http"
        assert _token(server) == MCP_TOKEN

    def test_url_with_surrounding_spaces_keeps_the_stored_token(
        self, organization, auth_client, gateway_push
    ):
        _config(organization)

        response = self._post(
            auth_client,
            "server-a",
            _bearer(ENCRYPTED_SENTINEL),
            url=" http://mcp/server-a ",
        )

        assert response.status_code == 200, response.data
        server = _active(organization).mcp["servers"]["server-a"]
        assert _token(server) == MCP_TOKEN

    def test_stdio_transport_with_the_placeholder_is_refused(
        self, organization, auth_client, gateway_push
    ):
        before = _config(organization)

        response = self._post(
            auth_client,
            "server-a",
            _bearer(ENCRYPTED_SENTINEL),
            transport="stdio",
        )

        assert response.status_code == 400
        assert "server-a" in json.dumps(response.data)
        self._assert_unchanged(organization, before, gateway_push)


@pytest.mark.integration
@pytest.mark.api
class TestUpdateConfig:
    def test_placeholder_in_a_patch_keeps_the_stored_values(
        self, organization, auth_client, gateway_push
    ):
        _config(organization)

        patch_body = {
            "mcp": {
                "servers": {
                    "server-a": {"auth": {"token": ENCRYPTED_SENTINEL}},
                    "server-b": {"auth": {"key": ENCRYPTED_SENTINEL}},
                },
            },
            "a2a": {
                "agents": {
                    "agent-a": {"auth": {"token": ENCRYPTED_SENTINEL}},
                },
            },
        }

        response = auth_client.post(UPDATE_CONFIG, patch_body, format="json")

        assert response.status_code == 200, response.data
        active = _active(organization)
        assert active.version == 2
        assert active.mcp == _mcp()
        assert active.a2a == _a2a()

    def test_placeholder_for_an_unknown_agent_is_refused(
        self, organization, auth_client, gateway_push
    ):
        before = _config(organization)

        patch_body = {
            "a2a": {
                "agents": {
                    "agent-new": {
                        "url": "http://a2a/agent-new",
                        "auth": _bearer(ENCRYPTED_SENTINEL),
                    },
                },
            },
        }

        response = auth_client.post(UPDATE_CONFIG, patch_body, format="json")

        assert response.status_code == 400
        assert "agent-new" in json.dumps(response.data)
        assert _active(organization).pk == before.pk
        assert _versions(organization) == 1
        gateway_push.assert_not_called()

    @pytest.mark.parametrize(
        "agent",
        [
            {"url": "http://a2a/elsewhere", "auth": {"token": ENCRYPTED_SENTINEL}},
            # A patch that leaves the token out keeps it the same way.
            {"url": "http://a2a/elsewhere"},
        ],
    )
    def test_changed_agent_url_with_the_stored_token_is_refused(
        self, organization, auth_client, gateway_push, agent
    ):
        before = _config(organization)
        patch_body = {"a2a": {"agents": {"agent-a": agent}}}

        response = auth_client.post(UPDATE_CONFIG, patch_body, format="json")

        assert response.status_code == 400
        assert "agent-a" in json.dumps(response.data)
        active = _active(organization)
        assert active.pk == before.pk
        assert active.a2a == _a2a()
        assert _versions(organization) == 1
        gateway_push.assert_not_called()

    def test_changed_agent_description_keeps_the_stored_token(
        self, organization, auth_client, gateway_push
    ):
        _config(organization)
        patch_body = {
            "a2a": {
                "agents": {
                    "agent-a": {
                        "description": "Updated agent",
                        "auth": {"token": ENCRYPTED_SENTINEL},
                    },
                },
            },
        }

        response = auth_client.post(UPDATE_CONFIG, patch_body, format="json")

        assert response.status_code == 200, response.data
        agent = _active(organization).a2a["agents"]["agent-a"]
        assert agent["description"] == "Updated agent"
        assert _token(agent) == A2A_TOKEN
        assert agent["url"] == "http://a2a/agent-a"


@pytest.mark.integration
@pytest.mark.api
class TestOrgConfigCreate:
    def test_saving_the_config_read_back_keeps_the_stored_values(
        self, organization, auth_client, org_config_push
    ):
        _config(organization)
        read = auth_client.get(f"{ORG_CONFIGS}active/")
        assert read.status_code == 200, read.data
        shown = read.data["result"]
        assert _token(shown["mcp"]["servers"]["server-a"]) == ENCRYPTED_SENTINEL

        response = auth_client.post(
            ORG_CONFIGS,
            {"mcp": shown["mcp"], "a2a": shown["a2a"]},
            format="json",
        )

        assert response.status_code == 200, response.data
        active = _active(organization)
        assert active.version == 2
        assert active.mcp == _mcp()
        assert active.a2a == _a2a()
        # The response shows the new version with the placeholder.
        body = _body(response)
        for value in STORED_VALUES:
            assert value not in body
        pushed = org_config_push.call_args.args[1]
        assert pushed.mcp == _mcp()

    def test_read_back_config_with_a_changed_url_is_refused(
        self, organization, auth_client, org_config_push
    ):
        before = _config(organization)
        shown = auth_client.get(f"{ORG_CONFIGS}active/").data["result"]
        shown["mcp"]["servers"]["server-a"]["url"] = ELSEWHERE_URL

        response = auth_client.post(
            ORG_CONFIGS,
            {"mcp": shown["mcp"], "a2a": shown["a2a"]},
            format="json",
        )

        assert response.status_code == 400
        assert "server-a" in json.dumps(response.data)
        active = _active(organization)
        assert active.pk == before.pk
        assert active.mcp == _mcp()
        assert _versions(organization) == 1
        org_config_push.assert_not_called()

    def test_placeholder_with_nothing_stored_is_refused(
        self, organization, auth_client, org_config_push
    ):
        before = _config(organization)
        mcp = _mcp()
        mcp["servers"]["server-new"] = {
            "url": "http://mcp/server-new",
            "auth": {"type": "bearer", "token": ENCRYPTED_SENTINEL},
        }

        response = auth_client.post(ORG_CONFIGS, {"mcp": mcp}, format="json")

        assert response.status_code == 400
        assert "server-new" in json.dumps(response.data)
        assert _active(organization).pk == before.pk
        assert _versions(organization) == 1
        org_config_push.assert_not_called()


# ---------------------------------------------------------------------------
# The gateway receives the stored values
# ---------------------------------------------------------------------------


@pytest.mark.integration
def test_gateway_payload_carries_the_stored_credentials(organization):
    config = _config(organization)

    with patch("agentcc.services.config_push._assemble_providers", return_value={}):
        payload = _build_payload(str(organization.id), config)

    body = json.dumps(payload)
    for value in STORED_VALUES:
        assert value in body
    assert ENCRYPTED_SENTINEL not in body


# ---------------------------------------------------------------------------
# Provider lookups by name stay within the request's workspace
# ---------------------------------------------------------------------------


@pytest.fixture
def other_workspace(organization, user):
    return Workspace.objects.create(
        name="Masking Other Workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )


def _provider(organization, name, workspace=None, **fields):
    row = AgentccProviderCredential.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        provider_name=name,
        display_name="Before",
        encrypted_credentials=CredentialManager.encrypt({"api_key": PROVIDER_KEY}),
        **fields,
    )
    # A save can fill the workspace from the request context; the row holds
    # exactly the workspace asked for.
    rows = AgentccProviderCredential.no_workspace_objects.filter(pk=row.pk)
    rows.update(workspace=workspace)
    row.refresh_from_db()
    assert row.workspace_id == (workspace.id if workspace else None)
    return row


def _update_provider(client, name):
    return client.post(
        UPDATE_PROVIDER,
        {"name": name, "config": {"display_name": "After"}},
        format="json",
    )


def _remove_provider(client, name):
    return client.post(REMOVE_PROVIDER, {"name": name}, format="json")


def _unchanged(row):
    saved = AgentccProviderCredential.no_workspace_objects.get(pk=row.pk)
    return (
        saved.display_name == row.display_name
        and saved.deleted is False
        and saved.updated_at == row.updated_at
    )


def _post_without_workspace(action, path, user, organization, data):
    """Call a gateway action as authentication leaves a request with no workspace."""
    clear_workspace_context()
    request = APIRequestFactory().post(path, data, format="json")
    request.organization = organization
    request.workspace = None
    force_authenticate(request, user=user)
    return AgentccGatewayViewSet.as_view({"post": action})(request, pk="default")


def _get_without_workspace(action, path, user, organization):
    """Read a gateway action as authentication leaves a request with no workspace."""
    clear_workspace_context()
    request = APIRequestFactory().get(path)
    request.organization = organization
    request.workspace = None
    force_authenticate(request, user=user)
    return AgentccGatewayViewSet.as_view({"get": action})(request, pk="default")


LIMIT_ERROR = "conn_pool_size: Must be greater than or equal to zero."


@pytest.mark.integration
@pytest.mark.api
class TestProviderLookupScope:
    def test_update_of_another_workspace_provider_is_not_found(
        self, organization, auth_client, other_workspace, provider_push
    ):
        row = _provider(organization, "scope-other", workspace=other_workspace)

        response = _update_provider(auth_client, "scope-other")

        assert response.status_code == 404
        assert _unchanged(row)
        rows = AgentccProviderCredential.no_workspace_objects.filter(
            organization=organization, provider_name="scope-other"
        )
        assert rows.count() == 1
        provider_push.assert_not_called()

    def test_remove_of_another_workspace_provider_is_not_found(
        self, organization, auth_client, other_workspace, provider_push
    ):
        row = _provider(organization, "scope-other", workspace=other_workspace)

        response = _remove_provider(auth_client, "scope-other")

        assert response.status_code == 404
        assert _unchanged(row)
        provider_push.assert_not_called()

    def test_organization_level_provider_is_updated_and_removed(
        self, organization, auth_client, provider_push
    ):
        row = _provider(organization, "scope-org")

        updated = _update_provider(auth_client, "scope-org")

        assert updated.status_code == 200, updated.data
        row.refresh_from_db()
        assert row.display_name == "After"

        removed = _remove_provider(auth_client, "scope-org")

        assert removed.status_code == 200, removed.data
        row.refresh_from_db()
        assert row.deleted is True

    def test_same_workspace_provider_is_updated_and_removed(
        self, organization, workspace, auth_client, provider_push
    ):
        row = _provider(organization, "scope-same", workspace=workspace)

        updated = _update_provider(auth_client, "scope-same")

        assert updated.status_code == 200, updated.data
        row.refresh_from_db()
        assert row.display_name == "After"

        removed = _remove_provider(auth_client, "scope-same")

        assert removed.status_code == 200, removed.data
        row.refresh_from_db()
        assert row.deleted is True

    def test_member_without_workspace_finds_no_provider(
        self, organization, provider_push
    ):
        row = _provider(organization, "scope-org")
        member = _org_user(organization, "member")

        updated = _post_without_workspace(
            "update_provider",
            UPDATE_PROVIDER,
            member,
            organization,
            {"name": "scope-org", "config": {"display_name": "After"}},
        )
        removed = _post_without_workspace(
            "remove_provider",
            REMOVE_PROVIDER,
            member,
            organization,
            {"name": "scope-org"},
        )

        assert updated.status_code == 404
        assert removed.status_code == 404
        assert _unchanged(row)
        provider_push.assert_not_called()

    def test_admin_without_workspace_removes_the_provider(
        self, organization, provider_push
    ):
        row = _provider(organization, "scope-org")
        admin = _org_user(organization, "admin")

        response = _post_without_workspace(
            "remove_provider",
            REMOVE_PROVIDER,
            admin,
            organization,
            {"name": "scope-org"},
        )

        assert response.status_code == 200, response.data
        row.refresh_from_db()
        assert row.deleted is True

    def test_config_lists_the_providers_update_and_remove_find(
        self, organization, workspace, auth_client, other_workspace, healthy_gateway
    ):
        _provider(organization, "scope-org")
        _provider(organization, "scope-same", workspace=workspace)
        _provider(organization, "scope-other", workspace=other_workspace)

        response = auth_client.get(GATEWAY_CONFIG)

        assert response.status_code == 200, response.data
        assert set(response.data["result"]["providers"]) == {"scope-org", "scope-same"}

    @pytest.mark.parametrize(
        ("role", "expected"),
        [("member", set()), ("admin", {"scope-org", "scope-other"})],
    )
    def test_config_without_workspace_follows_the_shared_rule(
        self, organization, other_workspace, healthy_gateway, role, expected
    ):
        _provider(organization, "scope-org")
        _provider(organization, "scope-other", workspace=other_workspace)
        user = _org_user(organization, role)

        response = _get_without_workspace("config", GATEWAY_CONFIG, user, organization)

        assert response.status_code == 200, response.data
        assert set(response.data["result"]["providers"]) == expected

    @pytest.mark.parametrize(
        ("placement", "limit_error"), [("other", True), ("same", False)]
    )
    def test_update_provider_limit_check_reads_only_providers_in_scope(
        self,
        organization,
        workspace,
        auth_client,
        other_workspace,
        provider_push,
        placement,
        limit_error,
    ):
        # The check allows a negative limit only as the stored one sent back.
        # A provider out of scope is not read, so its stored limit is not
        # one this request can send back.
        place = other_workspace if placement == "other" else workspace
        _provider(organization, "scope-limit", workspace=place, conn_pool_size=-1)
        payload = {
            "name": "scope-limit",
            "config": {"conn_pool_size": -1},
            "typo": True,
        }

        response = auth_client.post(UPDATE_PROVIDER, payload, format="json")

        assert response.status_code == 400
        expected = {"typo": ["Unknown field."]}
        if limit_error:
            expected["config"] = [LIMIT_ERROR]
        assert response.data["details"] == expected
        provider_push.assert_not_called()


@pytest.mark.integration
@pytest.mark.api
class TestProviderExtraConfigRead:
    def test_gateway_config_shows_only_the_derived_path_prefix(
        self, organization, auth_client, healthy_gateway
    ):
        _provider(
            organization,
            "scope-extra",
            extra_config={
                "api_path_prefix": "/v2",
                "client_secret": EXTRA_CONFIG_SECRET,
            },
        )

        response = auth_client.get(GATEWAY_CONFIG)

        assert response.status_code == 200, response.data
        provider = response.data["result"]["providers"]["scope-extra"]
        assert "extra_config" not in provider
        assert provider["api_path_prefix"] == "/v2"
        body = _body(response)
        assert EXTRA_CONFIG_SECRET not in body
        assert PROVIDER_KEY not in body
