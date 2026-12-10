"""Saved MCP server credentials read as the placeholder and are kept on save."""

from unittest.mock import MagicMock, patch

import pytest

from agentcc.mcp_settings import (
    MCP_CREDENTIAL_PLACEHOLDER,
    MCPCredentialNotKept,
    masked_mcp_settings,
    mcp_server_with_saved_credentials,
    mcp_with_saved_credentials,
)
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.serializers.org_config import AgentccOrgConfigSerializer

# Synthetic values only.
TOKEN = "synthetic-bearer-value-0001"
API_KEY = "synthetic-api-key-value-0002"
NEW_TOKEN = "synthetic-bearer-value-0003"
BEARER_URL = "https://bearer-tools.example.test/mcp"
KEYED_URL = "https://keyed-tools.example.test/mcp"
MOVED_URL = "https://moved-tools.example.test/mcp"

ORG_CONFIGS = "/agentcc/org-configs/"
GATEWAY = "/agentcc/gateways/default"
PUSH_FROM_ORG_CONFIG = (
    "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway"
)


def _saved_mcp():
    return {
        "enabled": True,
        "servers": {
            "bearer-tools": {
                "url": BEARER_URL,
                "transport": "http",
                "auth": {"type": "bearer", "token": TOKEN},
            },
            "keyed-tools": {
                "url": KEYED_URL,
                "transport": "http",
                "auth": {"type": "api_key", "header": "X-Tool-Key", "key": API_KEY},
            },
            "open-tools": {"url": "https://open-tools.example.test/mcp"},
        },
    }


def _one_server(auth):
    return {"servers": {"tools": {"url": BEARER_URL, "auth": auth}}}


def _make_config(user, version, is_active, mcp=None):
    return AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization,
        version=version,
        is_active=is_active,
        mcp=_saved_mcp() if mcp is None else mcp,
    )


def _active(user):
    return AgentccOrgConfig.no_workspace_objects.get(
        organization=user.organization, is_active=True, deleted=False
    )


def _assert_masked(response):
    assert response.status_code == 200, response.content
    body = response.content.decode()
    assert TOKEN not in body
    assert API_KEY not in body
    assert MCP_CREDENTIAL_PLACEHOLDER in body


def _pushed_mcp(gateway_request):
    puts = [
        call
        for call in gateway_request.call_args_list
        if call.args and call.args[0] == "PUT"
    ]
    assert puts
    return puts[-1].kwargs["json_body"]["mcp"]


class TestMaskedMCPSettings:
    def test_saved_token_and_key_read_as_the_placeholder(self):
        saved = _saved_mcp()

        masked = masked_mcp_settings(saved)

        servers = masked["servers"]
        assert servers["bearer-tools"] == {
            "url": BEARER_URL,
            "transport": "http",
            "auth": {"type": "bearer", "token": MCP_CREDENTIAL_PLACEHOLDER},
        }
        assert servers["keyed-tools"]["auth"] == {
            "type": "api_key",
            "header": "X-Tool-Key",
            "key": MCP_CREDENTIAL_PLACEHOLDER,
        }
        assert servers["open-tools"] == saved["servers"]["open-tools"]
        assert masked["enabled"] is True
        # The stored settings are left as they are.
        assert saved == _saved_mcp()

    @pytest.mark.parametrize(
        "mcp",
        [
            None,
            {},
            {"enabled": True, "servers": None},
            {"servers": {"tools": None}},
            _one_server(None),
            _one_server({"type": "bearer", "token": ""}),
            _one_server({"type": "bearer", "token": None}),
            _one_server({"type": "api_key", "header": "X-Tool-Key", "key": "  "}),
        ],
    )
    def test_nothing_saved_reads_as_stored(self, mcp):
        assert masked_mcp_settings(mcp) == mcp

    @pytest.mark.parametrize(
        "saved",
        [
            _saved_mcp(),
            {},
            {"enabled": True, "servers": None},
            {"servers": {"tools": "not-a-server"}},
            _one_server("not-auth"),
            _one_server({"type": "bearer", "token": "  "}),
            _one_server({"type": "bearer", "token": 7}),
            # A value saved as the placeholder text itself.
            _one_server({"type": "bearer", "token": MCP_CREDENTIAL_PLACEHOLDER}),
        ],
    )
    def test_a_read_sent_back_keeps_what_is_saved(self, saved):
        assert mcp_with_saved_credentials(masked_mcp_settings(saved), saved) == saved


class TestMCPWithSavedCredentials:
    def test_a_new_value_replaces_the_saved_one(self):
        saved = _saved_mcp()
        sent = masked_mcp_settings(saved)
        sent["servers"]["bearer-tools"]["auth"]["token"] = NEW_TOKEN

        kept = mcp_with_saved_credentials(sent, saved)

        assert kept["servers"]["bearer-tools"]["auth"]["token"] == NEW_TOKEN
        assert kept["servers"]["keyed-tools"]["auth"]["key"] == API_KEY

    def test_a_new_value_may_go_with_a_new_url(self):
        saved = _saved_mcp()
        sent = masked_mcp_settings(saved)
        server = sent["servers"]["bearer-tools"]
        server["url"] = MOVED_URL
        server["auth"]["token"] = NEW_TOKEN

        kept = mcp_with_saved_credentials(sent, saved)

        assert kept["servers"]["bearer-tools"] == server

    @pytest.mark.parametrize(
        "server_id, key", [("bearer-tools", "token"), ("keyed-tools", "key")]
    )
    def test_the_placeholder_with_a_new_url_is_refused(self, server_id, key):
        saved = _saved_mcp()
        sent = masked_mcp_settings(saved)
        sent["servers"][server_id]["url"] = MOVED_URL

        with pytest.raises(MCPCredentialNotKept) as refused:
            mcp_with_saved_credentials(sent, saved)

        message = str(refused.value)
        assert message.startswith(f"Enter mcp.servers.{server_id}.auth.{key} again.")
        assert TOKEN not in message
        assert API_KEY not in message

    def test_the_placeholder_under_another_server_id_is_refused(self):
        saved = _saved_mcp()
        sent = masked_mcp_settings(saved)
        sent["servers"]["renamed-tools"] = sent["servers"].pop("bearer-tools")

        with pytest.raises(MCPCredentialNotKept):
            mcp_with_saved_credentials(sent, saved)

    @pytest.mark.parametrize("saved", [None, {}, {"url": BEARER_URL}])
    def test_the_placeholder_with_nothing_saved_is_refused(self, saved):
        sent = {
            "url": BEARER_URL,
            "auth": {"type": "bearer", "token": MCP_CREDENTIAL_PLACEHOLDER},
        }

        with pytest.raises(MCPCredentialNotKept):
            mcp_server_with_saved_credentials("tools", sent, saved)


@pytest.mark.integration
@pytest.mark.api
class TestReadsShowThePlaceholder:
    def test_org_config_list_retrieve_and_active(self, auth_client, user):
        older = _make_config(user, version=1, is_active=False)
        config = _make_config(user, version=2, is_active=True)

        for url in (
            ORG_CONFIGS,
            f"{ORG_CONFIGS}{config.id}/",
            f"{ORG_CONFIGS}{older.id}/",
            f"{ORG_CONFIGS}active/",
        ):
            _assert_masked(auth_client.get(url))

        active = auth_client.get(f"{ORG_CONFIGS}active/").json()["result"]
        assert active["mcp"] == masked_mcp_settings(_saved_mcp())

    def test_serializing_leaves_the_saved_values(self, user):
        config = _make_config(user, version=1, is_active=True)

        data = AgentccOrgConfigSerializer(config).data

        assert data["mcp"] == masked_mcp_settings(_saved_mcp())
        assert config.mcp == _saved_mcp()

    @patch("agentcc.views.gateway.get_gateway_client")
    def test_gateway_config(self, mock_get_client, auth_client, user):
        mock_get_client.return_value = MagicMock()
        _make_config(user, version=1, is_active=True)

        response = auth_client.get(f"{GATEWAY}/config/")

        _assert_masked(response)
        result = response.json()["result"]
        assert result["mcp"] == masked_mcp_settings(_saved_mcp())

    def test_version_diff(self, auth_client, user):
        older = _make_config(user, version=1, is_active=False, mcp={})
        newer = _make_config(user, version=2, is_active=True)

        response = auth_client.get(
            f"{ORG_CONFIGS}{newer.id}/diff/", {"compare_to": str(older.id)}
        )

        _assert_masked(response)
        added = response.json()["result"]["mcp"]["added"]
        assert added["servers"] == masked_mcp_settings(_saved_mcp())["servers"]

    @patch(PUSH_FROM_ORG_CONFIG, return_value=True)
    def test_activate_response(self, mock_push, auth_client, user):
        _make_config(user, version=1, is_active=True, mcp={})
        target = _make_config(user, version=2, is_active=False)

        response = auth_client.post(f"{ORG_CONFIGS}{target.id}/activate/")

        _assert_masked(response)
        # The gateway is sent the saved values, and the read changed none.
        assert mock_push.call_args.args[1].mcp == _saved_mcp()


@pytest.mark.integration
@pytest.mark.api
class TestSavesKeepTheSavedCredentials:
    @patch("agentcc.services.gateway_client.GatewayClient._request")
    def test_org_config_save_of_a_read(self, gateway_request, auth_client, user):
        _make_config(user, version=1, is_active=True)
        read = auth_client.get(f"{ORG_CONFIGS}active/").json()["result"]

        # A save of another section sends every section back as it was read.
        response = auth_client.post(
            ORG_CONFIGS,
            {"mcp": read["mcp"], "routing": {"strategy": "round_robin"}},
            format="json",
        )

        _assert_masked(response)
        assert _active(user).version == 2
        assert _active(user).mcp == _saved_mcp()
        pushed = _pushed_mcp(gateway_request)
        assert pushed["servers"]["bearer-tools"]["auth"]["token"] == TOKEN
        assert pushed["servers"]["keyed-tools"]["auth"]["key"] == API_KEY

    @patch(PUSH_FROM_ORG_CONFIG, return_value=True)
    def test_org_config_save_needs_the_value_for_a_new_url(
        self, mock_push, auth_client, user
    ):
        config = _make_config(user, version=1, is_active=True)
        mcp = masked_mcp_settings(_saved_mcp())
        mcp["servers"]["bearer-tools"]["url"] = MOVED_URL

        response = auth_client.post(ORG_CONFIGS, {"mcp": mcp}, format="json")

        assert response.status_code == 400
        assert "mcp.servers.bearer-tools.auth.token" in response.content.decode()
        assert _active(user).id == config.id
        mock_push.assert_not_called()

    @patch("agentcc.services.gateway_client.GatewayClient._request")
    def test_mcp_server_edit_of_a_read(self, gateway_request, auth_client, user):
        _make_config(user, version=1, is_active=True)
        read = auth_client.get(f"{ORG_CONFIGS}active/").json()["result"]
        server = read["mcp"]["servers"]["bearer-tools"]
        server["tools_cache_ttl"] = "5m"

        response = auth_client.post(
            f"{GATEWAY}/update-mcp-server/",
            {"server_id": "bearer-tools", "config": server},
            format="json",
        )

        assert response.status_code == 200, response.content
        saved = _active(user).mcp["servers"]["bearer-tools"]
        assert saved["auth"] == {"type": "bearer", "token": TOKEN}
        assert saved["tools_cache_ttl"] == "5m"
        assert MCP_CREDENTIAL_PLACEHOLDER not in str(_active(user).mcp)
        pushed = _pushed_mcp(gateway_request)
        assert pushed["servers"]["bearer-tools"]["auth"]["token"] == TOKEN

    @patch("agentcc.views.gateway.push_org_config", return_value=True)
    def test_mcp_server_edit_needs_the_value_for_a_new_url(
        self, mock_push, auth_client, user
    ):
        config = _make_config(user, version=1, is_active=True)
        server = masked_mcp_settings(_saved_mcp())["servers"]["keyed-tools"]
        server["url"] = MOVED_URL

        response = auth_client.post(
            f"{GATEWAY}/update-mcp-server/",
            {"server_id": "keyed-tools", "config": server},
            format="json",
        )

        assert response.status_code == 400
        assert "mcp.servers.keyed-tools.auth.key" in response.content.decode()
        assert _active(user).id == config.id
        mock_push.assert_not_called()

    @patch("agentcc.views.gateway.push_org_config", return_value=True)
    def test_config_patch_keeps_the_saved_values(self, mock_push, auth_client, user):
        turned_off = {**_saved_mcp(), "enabled": False}
        _make_config(user, version=1, is_active=True, mcp=turned_off)

        response = auth_client.post(
            f"{GATEWAY}/update-config/", {"mcp": {"enabled": True}}, format="json"
        )

        assert response.status_code == 200, response.content
        assert _active(user).mcp == _saved_mcp()
        assert mock_push.call_args.args[1].mcp == _saved_mcp()

    @patch("agentcc.views.gateway.push_org_config", return_value=True)
    def test_config_patch_of_a_url_needs_the_value_again(
        self, mock_push, auth_client, user
    ):
        config = _make_config(user, version=1, is_active=True)
        moved = {"servers": {"bearer-tools": {"url": MOVED_URL}}}

        refused = auth_client.post(
            f"{GATEWAY}/update-config/", {"mcp": moved}, format="json"
        )

        assert refused.status_code == 400
        assert "mcp.servers.bearer-tools.auth.token" in refused.content.decode()
        assert _active(user).id == config.id
        mock_push.assert_not_called()

        moved["servers"]["bearer-tools"]["auth"] = {"token": NEW_TOKEN}
        response = auth_client.post(
            f"{GATEWAY}/update-config/", {"mcp": moved}, format="json"
        )

        assert response.status_code == 200, response.content
        saved = _active(user).mcp["servers"]["bearer-tools"]
        assert saved["url"] == MOVED_URL
        assert saved["auth"] == {"type": "bearer", "token": NEW_TOKEN}
