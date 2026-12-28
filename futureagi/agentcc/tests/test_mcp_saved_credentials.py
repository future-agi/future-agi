"""Saved MCP server credentials read as the placeholder and are kept on save."""

import json
from unittest.mock import MagicMock, patch

import pytest
from django.db import DataError
from structlog.testing import capture_logs

from agentcc.mcp_settings import (
    MCP_CREDENTIAL_CHANGED,
    MCP_CREDENTIAL_PLACEHOLDER,
    MCPCredentialNotKept,
    MCPTextRefused,
    masked_mcp_pair,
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
        assert "auth" not in saved
        assert saved["credential"]["mode"] == "shared"
        assert saved["tools_cache_ttl"] == "5m"
        assert MCP_CREDENTIAL_PLACEHOLDER not in str(_active(user).mcp)
        pushed = _pushed_mcp(gateway_request)["servers"]["bearer-tools"]
        assert pushed["credential"]["secret"]["value"] == TOKEN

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
        assert "auth" not in saved
        assert saved["credential"]["state"] == "active"

    @patch("agentcc.views.gateway.push_org_config", return_value=True)
    def test_mcp_server_edit_with_a_new_server_id_needs_the_value(
        self, mock_push, auth_client, user
    ):
        config = _make_config(user, version=1, is_active=True)
        server = masked_mcp_settings(_saved_mcp())["servers"]["bearer-tools"]

        response = auth_client.post(
            f"{GATEWAY}/update-mcp-server/",
            {"server_id": "other-tools", "config": server},
            format="json",
        )

        assert response.status_code == 400
        assert "mcp.servers.other-tools.auth.token" in response.content.decode()
        assert TOKEN not in response.content.decode()
        assert _active(user).id == config.id
        mock_push.assert_not_called()

    @patch(PUSH_FROM_ORG_CONFIG, return_value=True)
    def test_org_config_save_with_a_renamed_server_needs_the_value(
        self, mock_push, auth_client, user
    ):
        config = _make_config(user, version=1, is_active=True)
        mcp = masked_mcp_settings(_saved_mcp())
        mcp["servers"]["renamed-tools"] = mcp["servers"].pop("bearer-tools")

        response = auth_client.post(ORG_CONFIGS, {"mcp": mcp}, format="json")

        assert response.status_code == 400
        assert "mcp.servers.renamed-tools.auth.token" in response.content.decode()
        assert TOKEN not in response.content.decode()
        assert _active(user).id == config.id
        mock_push.assert_not_called()


class TestMCPTextRefusedBeforeRestore:
    def test_a_nul_beside_a_placeholder_is_refused(self):
        saved = _saved_mcp()
        sent = masked_mcp_settings(saved)
        sent["servers"]["bearer-tools"]["auth"]["key"] = "\x00"

        with pytest.raises(MCPTextRefused) as refused:
            mcp_with_saved_credentials(sent, saved)

        message = str(refused.value)
        assert "bearer-tools.auth.key" in message
        assert TOKEN not in message

    def test_a_nul_in_a_server_is_refused(self):
        sent = {
            "url": BEARER_URL,
            "auth": {
                "type": "bearer",
                "token": MCP_CREDENTIAL_PLACEHOLDER,
                "key": "\x00",
            },
        }
        saved = _saved_mcp()["servers"]["bearer-tools"]

        with pytest.raises(MCPTextRefused) as refused:
            mcp_server_with_saved_credentials("bearer-tools", sent, saved)

        assert TOKEN not in str(refused.value)

    def test_text_that_is_not_utf8_is_refused(self):
        saved = _saved_mcp()
        sent = masked_mcp_settings(saved)
        sent["servers"]["bearer-tools"]["auth"]["key"] = "\ud800"

        with pytest.raises(MCPTextRefused):
            mcp_with_saved_credentials(sent, saved)


class TestMaskedMCPPair:
    def test_a_rotated_credential_shows_as_changed(self):
        old = _saved_mcp()
        new = _saved_mcp()
        new["servers"]["bearer-tools"]["auth"]["token"] = NEW_TOKEN

        old_masked, new_masked = masked_mcp_pair(old, new)

        assert (
            old_masked["servers"]["bearer-tools"]["auth"]["token"]
            == MCP_CREDENTIAL_PLACEHOLDER
        )
        assert (
            new_masked["servers"]["bearer-tools"]["auth"]["token"]
            == MCP_CREDENTIAL_CHANGED
        )
        assert (
            new_masked["servers"]["keyed-tools"]["auth"]["key"]
            == MCP_CREDENTIAL_PLACEHOLDER
        )
        assert TOKEN not in str((old_masked, new_masked))
        assert NEW_TOKEN not in str((old_masked, new_masked))

    def test_an_unchanged_credential_shows_as_the_placeholder(self):
        old_masked, new_masked = masked_mcp_pair(_saved_mcp(), _saved_mcp())

        assert old_masked == new_masked == masked_mcp_settings(_saved_mcp())


def _database_refusal():
    # Shaped like the database's refusal of a NUL: it quotes saved JSON.
    return DataError(
        f'unsupported Unicode escape sequence CONTEXT: {{"token": "{TOKEN}", "k'
    )


SAVE_FAILED = "The config could not be saved. Check the values and retry."


def _assert_nothing_repeated(response, logs):
    body = response.content.decode()
    assert response.status_code == 400
    assert SAVE_FAILED in body
    assert TOKEN not in body
    assert API_KEY not in body
    assert TOKEN not in str(logs)
    assert API_KEY not in str(logs)
    errors = [entry for entry in logs if entry.get("error_type") == "DataError"]
    assert errors
    # Only the event and the error type are logged (the log level is added
    # by the logger itself).
    for entry in errors:
        assert set(entry) - {"log_level"} == {"event", "error_type"}


def _assert_nul_refused(response):
    body = response.content.decode()
    assert response.status_code == 400
    assert "cannot hold a NUL character" in body
    assert "auth.key" in body
    assert SAVE_FAILED not in body
    assert TOKEN not in body


@pytest.mark.integration
@pytest.mark.api
class TestSaveFailuresRepeatNoSavedValue:
    NUL_SIBLING = {
        "type": "bearer",
        "token": MCP_CREDENTIAL_PLACEHOLDER,
        "key": "\x00",
    }

    def _sent(self):
        server = masked_mcp_settings(_saved_mcp())["servers"]["bearer-tools"]
        server["auth"] = dict(self.NUL_SIBLING)
        return server

    @patch(PUSH_FROM_ORG_CONFIG, return_value=True)
    def test_org_config_save_refuses_a_nul_beside_a_placeholder(
        self, mock_push, auth_client, user
    ):
        config = _make_config(user, version=1, is_active=True)
        mcp = {"servers": {"bearer-tools": self._sent()}}

        response = auth_client.post(ORG_CONFIGS, {"mcp": mcp}, format="json")

        _assert_nul_refused(response)
        assert "servers.bearer-tools.auth.key" in response.content.decode()
        assert _active(user).id == config.id
        mock_push.assert_not_called()

    @patch("agentcc.views.gateway.push_org_config", return_value=True)
    def test_mcp_server_edit_refuses_a_nul_beside_a_placeholder(
        self, mock_push, auth_client, user
    ):
        config = _make_config(user, version=1, is_active=True)

        response = auth_client.post(
            f"{GATEWAY}/update-mcp-server/",
            {"server_id": "bearer-tools", "config": self._sent()},
            format="json",
        )

        _assert_nul_refused(response)
        assert "mcp.servers.bearer-tools" in response.content.decode()
        assert _active(user).id == config.id
        mock_push.assert_not_called()

    @patch("agentcc.views.gateway.push_org_config", return_value=True)
    def test_config_patch_refuses_a_nul_beside_a_placeholder(
        self, mock_push, auth_client, user
    ):
        config = _make_config(user, version=1, is_active=True)
        patch_body = {"servers": {"bearer-tools": {"auth": dict(self.NUL_SIBLING)}}}

        response = auth_client.post(
            f"{GATEWAY}/update-config/", {"mcp": patch_body}, format="json"
        )

        _assert_nul_refused(response)
        assert _active(user).id == config.id
        mock_push.assert_not_called()

    @patch(PUSH_FROM_ORG_CONFIG, return_value=True)
    def test_org_config_save_error_repeats_no_saved_value(
        self, mock_push, auth_client, user
    ):
        _make_config(user, version=1, is_active=True)
        read = auth_client.get(f"{ORG_CONFIGS}active/").json()["result"]

        with (
            patch.object(AgentccOrgConfig, "save", side_effect=_database_refusal()),
            capture_logs() as logs,
        ):
            response = auth_client.post(
                ORG_CONFIGS, {"mcp": read["mcp"]}, format="json"
            )

        _assert_nothing_repeated(response, logs)

    @patch("agentcc.views.gateway.push_org_config", return_value=True)
    def test_mcp_server_edit_error_repeats_no_saved_value(
        self, mock_push, auth_client, user
    ):
        _make_config(user, version=1, is_active=True)
        read = auth_client.get(f"{ORG_CONFIGS}active/").json()["result"]
        server = read["mcp"]["servers"]["bearer-tools"]

        with (
            patch.object(AgentccOrgConfig, "save", side_effect=_database_refusal()),
            capture_logs() as logs,
        ):
            response = auth_client.post(
                f"{GATEWAY}/update-mcp-server/",
                {"server_id": "bearer-tools", "config": server},
                format="json",
            )

        _assert_nothing_repeated(response, logs)

    @patch("agentcc.views.gateway.push_org_config", return_value=True)
    def test_config_patch_error_repeats_no_saved_value(
        self, mock_push, auth_client, user
    ):
        _make_config(user, version=1, is_active=True)

        with (
            patch.object(AgentccOrgConfig, "save", side_effect=_database_refusal()),
            capture_logs() as logs,
        ):
            response = auth_client.post(
                f"{GATEWAY}/update-config/",
                {"mcp": {"enabled": False}},
                format="json",
            )

        _assert_nothing_repeated(response, logs)

    @pytest.mark.parametrize(
        ("config", "message"),
        [
            ({"blocked_tools": ["a\x00b"]}, "cannot hold a NUL character"),
            ({"enabled": True, "note": "\x00"}, "cannot hold a NUL character"),
            ({"bad\x00key": ["shell"]}, "cannot hold a NUL character"),
            ({"blocked_tools": ["\ud800"]}, "UTF-8"),
            ({"bad\ud800key": True}, "UTF-8"),
        ],
    )
    @patch("agentcc.views.gateway.push_org_config", return_value=True)
    def test_mcp_guardrails_refuse_unsavable_text(
        self, mock_push, auth_client, user, config, message
    ):
        saved = _make_config(user, version=1, is_active=True)

        # Sent as escaped JSON text: the test client's JSON renderer cannot
        # encode a lone surrogate, while a client's escaped one parses into it.
        response = auth_client.post(
            f"{GATEWAY}/update-mcp-guardrails/",
            json.dumps({"config": config}),
            content_type="application/json",
        )

        body = response.content.decode()
        assert response.status_code == 400
        assert message in body
        assert "mcp.guardrails" in body
        assert SAVE_FAILED not in body
        assert TOKEN not in body
        assert _active(user).id == saved.id
        assert "guardrails" not in (_active(user).mcp or {})
        mock_push.assert_not_called()

    @patch("agentcc.views.gateway.push_org_config", return_value=True)
    def test_mcp_guardrails_error_repeats_no_saved_value(
        self, mock_push, auth_client, user
    ):
        _make_config(user, version=1, is_active=True)

        with (
            patch.object(AgentccOrgConfig, "save", side_effect=_database_refusal()),
            capture_logs() as logs,
        ):
            response = auth_client.post(
                f"{GATEWAY}/update-mcp-guardrails/",
                {"config": {"enabled": True}},
                format="json",
            )

        _assert_nothing_repeated(response, logs)


class TestManagedToolsCredentialMasking:
    @pytest.mark.parametrize("mt_key", ["managed_tools", "managedTools"])
    def test_managed_tools_secret_is_masked_and_restored_round_trip(self, mt_key):
        saved = {
            "enabled": True,
            mt_key: {
                "enabled": True,
                "credentials": {
                    "fagi.web": {
                        "mode": "shared",
                        "kind": "api_key",
                        "secret": {
                            "type": "api_key",
                            "header": "X-API-Key",
                            "value": API_KEY,
                            "parts": [
                                {"in": "header", "name": "X-Part", "value": TOKEN}
                            ],
                        },
                    },
                    "fagi.legacy": {
                        "mode": "shared",
                        "secret": NEW_TOKEN,
                    },
                    "fagi.empty": {
                        "mode": "shared",
                        "secret": {"type": "api_key", "value": ""},
                    },
                },
            },
        }
        snapshot = json.loads(json.dumps(saved))

        masked = masked_mcp_settings(saved)
        assert saved == snapshot

        creds = masked[mt_key]["credentials"]
        assert creds["fagi.web"]["secret"]["value"] == MCP_CREDENTIAL_PLACEHOLDER
        assert (
            creds["fagi.web"]["secret"]["parts"][0]["value"]
            == MCP_CREDENTIAL_PLACEHOLDER
        )
        assert creds["fagi.legacy"]["secret"] == MCP_CREDENTIAL_PLACEHOLDER
        assert creds["fagi.empty"]["secret"]["value"] == ""
        assert API_KEY not in json.dumps(masked)
        assert TOKEN not in json.dumps(masked)
        assert NEW_TOKEN not in json.dumps(masked)

        restored = mcp_with_saved_credentials(masked, saved)
        assert restored == saved

    @pytest.mark.parametrize("mt_key", ["managed_tools", "managedTools"])
    def test_managed_tools_placeholder_without_saved_value_is_refused(self, mt_key):
        sent = {
            mt_key: {
                "credentials": {
                    "fagi.web": {
                        "secret": {
                            "type": "api_key",
                            "value": MCP_CREDENTIAL_PLACEHOLDER,
                        }
                    }
                }
            }
        }
        with pytest.raises(MCPCredentialNotKept) as exc_info:
            mcp_with_saved_credentials(sent, {})
        assert f"mcp.{mt_key}.credentials.fagi.web.secret.value" in str(exc_info.value)

    @pytest.mark.parametrize("mt_key", ["managed_tools", "managedTools"])
    def test_managed_tools_pair_hides_values_and_marks_changes(self, mt_key):
        old = {
            mt_key: {
                "credentials": {
                    "fagi.web": {
                        "secret": {
                            "type": "api_key",
                            "value": API_KEY,
                            "parts": [
                                {"in": "header", "name": "X-Part", "value": TOKEN}
                            ],
                        }
                    },
                    "fagi.legacy": {"secret": TOKEN},
                }
            }
        }
        new = {
            mt_key: {
                "credentials": {
                    "fagi.web": {
                        "secret": {
                            "type": "api_key",
                            "value": NEW_TOKEN,
                            "parts": [
                                {"in": "header", "name": "X-Part", "value": TOKEN}
                            ],
                        }
                    },
                    "fagi.legacy": {"secret": NEW_TOKEN},
                }
            }
        }

        old_masked, new_masked = masked_mcp_pair(old, new)
        for text in (json.dumps(old_masked), json.dumps(new_masked)):
            assert API_KEY not in text
            assert TOKEN not in text
            assert NEW_TOKEN not in text

        old_web = old_masked[mt_key]["credentials"]["fagi.web"]["secret"]
        new_web = new_masked[mt_key]["credentials"]["fagi.web"]["secret"]
        assert old_web["value"] == MCP_CREDENTIAL_PLACEHOLDER
        assert new_web["value"] == MCP_CREDENTIAL_CHANGED
        assert new_web["parts"][0]["value"] == MCP_CREDENTIAL_PLACEHOLDER
        assert (
            old_masked[mt_key]["credentials"]["fagi.legacy"]["secret"]
            == MCP_CREDENTIAL_PLACEHOLDER
        )
        assert (
            new_masked[mt_key]["credentials"]["fagi.legacy"]["secret"]
            == MCP_CREDENTIAL_CHANGED
        )
