"""A connector lives on its own virtual server, and /mcp stays as it was.

The gateway is faked at its HTTP client. Key values are synthetic.
"""

import copy
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from agentcc.models.mcp_credential import AgentccMCPCredential
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services import connector_k2
from agentcc.services import connector_oauth_discovery as discovery
from agentcc.services.gateway_client import GatewayClientError
from agentcc.services.mcp_default_server import DEFAULT_DESCRIPTION, DEFAULT_TITLE
from agentcc.tests.test_managed_connector_integration import (
    _configure_test_catalog,
    write_catalog,
)
from agentcc.tests.test_mcp_console_server_token import (
    PROBE,
    gateway,  # noqa: F401
    tool_listing,
)
from agentcc.views.connector_catalog import ConnectorAddResponseSerializer

KEY = "synthetic-connector-value-0001"
ADD = "/agentcc/connectors/apps/tavily/add/"
A = {"url": "https://a.example.test/mcp", "transport": "http"}
B = {"url": "https://b.example.test/mcp", "transport": "http"}
OWN_KEY = {"provider": "tavily-key", "credential": {"value": KEY}}
MANAGED = {"provider": "managed"}


def _vs(number, *members, **access):
    return {
        "id": f"vs_01M4ZEB9E0J3AADR85Z4T442{number}X",
        "members": list(members),
        "access": access,
    }


STARTS = {
    "own servers, no virtual server": {
        "servers": {"a": A, "b": B},
        "access": {"default": "allow"},
    },
    "own default limited to a key": {
        "servers": {"a": A, "b": B},
        "access": {"default": "deny"},
        "virtual_servers": {"default": _vs(1, "a", keys=["key-1"])},
        "pinning": {"pins": {"a/search": "1" * 64}},
    },
    "another organization default": {
        "servers": {"a": A, "b": B},
        "access": {"default": "allow"},
        "virtual_servers": {"aaa": _vs(2, "a", default_for_org=True)},
    },
    "own default for the organization": {
        "servers": {"a": A, "b": B},
        "access": {"default": "allow"},
        "virtual_servers": {"default": _vs(3, "b", default_for_org=True)},
    },
    "no access section": {"servers": {"a": A}},
    "no server": {"servers": {}},
}


@pytest.fixture
def managed_ready(monkeypatch):
    monkeypatch.setenv("AGENTCC_MCP_DJANGO_BASE_URL", "http://127.0.0.1:8000")
    monkeypatch.setenv("AGENTCC_MCP_DJANGO_SECRET", "synthetic-internal-value")
    monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "synthetic-admin-value")
    monkeypatch.setenv("MANAGED_VENDOR_KEY_TAVILY", "synthetic-platform-value")


@pytest.fixture
def call(
    auth_client,
    managed_ready,
    tmp_path,
    monkeypatch,
    django_capture_on_commit_callbacks,
):
    _configure_test_catalog(tmp_path, monkeypatch)

    def send(method, body=None):
        with django_capture_on_commit_callbacks(execute=True):
            return getattr(auth_client, method)(ADD, body, format="json")

    return send


def _seed(user, start):
    return _save(user, STARTS[start])


def _save(user, mcp):
    mcp = {"enabled": True, **copy.deepcopy(mcp)}
    AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization, version=1, is_active=True, mcp=mcp
    )
    return mcp


def _rest(mcp):
    """``mcp`` without the connector's own entries. An empty map is no map."""
    rest = copy.deepcopy(mcp)
    pins = rest.pop("pinning", {}).get("pins", {})
    pins = {key: pin for key, pin in pins.items() if not key.startswith("tavily/")}
    if pins:
        rest["pinning"] = {"pins": pins}
    for section in ("servers", "virtual_servers"):
        rest.setdefault(section, {}).pop("tavily", None)
        if not rest[section]:
            del rest[section]
    return rest


def _pushed(gateway):  # noqa: F811
    return gateway.configs[-1]["mcp"]


@pytest.mark.django_db
@pytest.mark.parametrize("body", [OWN_KEY, MANAGED], ids=["own key", "managed"])
def test_a_connector_gets_its_own_virtual_server(call, gateway, user, body):  # noqa: F811
    _seed(user, "own servers, no virtual server")
    response = call("post", body)
    assert response.status_code == 201, response.content
    answer = ConnectorAddResponseSerializer(data=response.json())
    answer.is_valid(raise_exception=True)
    assert response.json()["result"].keys() <= answer.fields["result"].fields.keys()
    own = _pushed(gateway).get("virtual_servers", {}).get("tavily")
    assert own is not None, "the connector has no virtual server of its own"
    assert own["members"] == ["tavily"] and own["id"]


@pytest.mark.django_db
@pytest.mark.parametrize("start", STARTS)
def test_adding_a_connector_changes_nothing_else(call, gateway, user, start):  # noqa: F811
    before = _seed(user, start)
    response = call("post", OWN_KEY)
    assert response.status_code == 201, response.content
    pushed = copy.deepcopy(_pushed(gateway))
    if start in {"own servers, no virtual server", "no server"}:
        default_vs = pushed["virtual_servers"].pop("default")
        expected_members = (
            ["a", "b", "tavily"]
            if start == "own servers, no virtual server"
            else ["tavily"]
        )
        assert default_vs["id"].startswith("vs_")
        assert default_vs["title"] == DEFAULT_TITLE
        assert default_vs["description"] == DEFAULT_DESCRIPTION
        assert default_vs["members"] == expected_members
        assert default_vs["access"]["default_for_org"] is True
        if start == "no server":
            assert pushed.pop("access") == {"default": "allow"}
    assert _rest(pushed) == _rest(before)


@pytest.mark.django_db
@pytest.mark.parametrize("start", STARTS)
def test_removing_it_gives_back_what_was_there(call, gateway, user, start):  # noqa: F811
    before = _seed(user, start)
    assert call("post", OWN_KEY).status_code == 201
    response = call("delete")
    assert response.status_code == 200, response.content
    after = copy.deepcopy(_pushed(gateway))
    if start == "no server":
        assert after.pop("access") == {"default": "allow"}
    assert _rest(after) == _rest(before)
    assert "tavily" not in after.get("servers", {})
    assert "tavily" not in after.get("virtual_servers", {})
    pins = after.get("pinning", {}).get("pins", {})
    assert not [key for key in pins if key.startswith("tavily/")]


@pytest.mark.django_db
def test_with_mcp_off_for_the_deployment_nothing_is_added(call, gateway, user):  # noqa: F811
    before = _seed(user, "own servers, no virtual server")
    off = GatewayClientError("not found", status_code=404)
    with patch(PROBE, side_effect=off):
        response = call("post", OWN_KEY)
    assert response.status_code == 404
    assert response.json()["code"] == "gateway_mcp_disabled"
    assert response.json()["result"] == (
        "MCP is turned off for this deployment, so no app can be added."
    )
    assert gateway.configs == []
    active = AgentccOrgConfig.no_workspace_objects.get(
        organization=user.organization, is_active=True
    )
    assert active.version == 1 and active.mcp == before
    assert not AgentccMCPCredential.objects.filter(
        organization=user.organization
    ).exists()


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("switch", "code"),
    [
        ("AGENTCC_MCP_CATALOG_ENABLED", "mcp_catalog_disabled"),
        ("AGENTCC_MCP_CREDENTIAL_VAULT_ENABLED", "mcp_credential_vault_disabled"),
        ("AGENTCC_MCP_VIRTUAL_SERVERS_ENABLED", "mcp_virtual_servers_disabled"),
    ],
)
def test_a_switch_that_is_off_refuses_the_add_and_the_removal(
    call,
    gateway,  # noqa: F811
    settings,
    switch,
    code,
):
    setattr(settings, switch, False)
    refused = call("post", OWN_KEY)
    assert (refused.status_code, refused.json()["code"]) == (409, code)
    assert gateway.probes == [] and gateway.configs == []

    setattr(settings, switch, True)
    assert call("post", OWN_KEY).status_code == 201
    added = _pushed(gateway)
    setattr(settings, switch, False)
    refused = call("delete")
    assert (refused.status_code, refused.json()["code"]) == (409, code)
    assert _pushed(gateway) == added

    setattr(settings, switch, True)
    assert call("delete").status_code == 200


@pytest.mark.django_db
def test_an_answer_with_the_probe_follows_the_contract(call, gateway):  # noqa: F811
    response = call("post", {**OWN_KEY, "probe": True})
    assert response.status_code == 201, response.content
    probe = response.json()["result"]["probe"]
    assert probe["ok"] is True and probe["tool_count"] > 0
    answer = ConnectorAddResponseSerializer(data=response.json())
    answer.is_valid(raise_exception=True)
    assert answer.validated_data["result"]["probe"] == probe


@pytest.mark.django_db
@pytest.mark.parametrize("off", [{"enabled": False}, {}], ids=["off", "never set"])
def test_an_add_turns_mcp_on_for_the_organization(call, gateway, user, off):  # noqa: F811
    AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization,
        version=1,
        is_active=True,
        mcp={**off, "servers": {"a": A}, "access": {"default": "deny"}},
    )
    response = call("post", OWN_KEY)
    assert response.status_code == 201, response.content
    assert response.json()["result"]["mcp_turned_on"] is True
    after = _pushed(gateway)
    assert after["enabled"] is True
    assert after["access"] == {"default": "deny"}
    assert after["servers"]["a"] == A


AIRTABLE = "/agentcc/connectors/apps/airtable/"


@pytest.mark.django_db
def test_an_app_that_signs_in_names_the_provider_that_takes_a_key(
    auth_client,
    gateway,  # noqa: F811
):
    response = auth_client.post(f"{AIRTABLE}add/", {}, format="json")
    assert response.status_code == 409
    body = response.json()
    assert body["code"] == "oauth_configuration_required"
    assert "Configure the OAuth app before signing in." in body["result"]
    assert "Providers of airtable you can add: pat." in body["result"]
    assert gateway.configs == []

    # A caller that chose the provider gets the reason alone.
    chosen = auth_client.post(f"{AIRTABLE}add/", {"provider": "mcp"}, format="json")
    assert chosen.json()["code"] == "oauth_configuration_required"
    assert "pat" not in chosen.json()["result"]


@pytest.mark.django_db
def test_an_app_that_only_signs_in_names_no_provider(auth_client, gateway):  # noqa: F811
    response = auth_client.post(
        "/agentcc/connectors/apps/asana/add/", {}, format="json"
    )
    assert response.status_code == 409
    assert response.json()["code"] == "oauth_configuration_required"
    assert response.json()["result"] == "Configure the OAuth app before signing in."
    assert gateway.configs == []


@pytest.mark.django_db
def test_a_later_server_is_not_held_by_the_pins_of_a_removed_one(call, gateway, user):  # noqa: F811
    _save(user, {"servers": {}, "pinning": {"pins": {"tavily/search": "2" * 64}}})
    assert call("post", OWN_KEY).status_code == 201
    assert call("delete").status_code == 200
    changed = tool_listing("search", writes=("publish",), revision="3" * 64)
    with patch(PROBE, return_value=changed):
        assert call("post", OWN_KEY).status_code == 201
    assert _pushed(gateway)["pinning"]["pins"] == {
        "tavily/search": "3" * 64,
        "tavily/publish": "3" * 64,
    }


UNREADABLE = {
    "missing": None,
    "not JSON": "{",
    "another format": json.dumps({"schema": "other/v9", "apps": [], "providers": []}),
}


@pytest.mark.django_db
@pytest.mark.parametrize("content", UNREADABLE.values(), ids=UNREADABLE)
def test_an_own_catalog_that_cannot_be_read_adds_nothing(
    auth_client,
    gateway,  # noqa: F811
    tmp_path,
    monkeypatch,
    content,
):
    """The packaged catalog has airtable/pat; it never takes the file's place."""
    own = tmp_path / "own-catalog.json"
    if content is not None:
        own.write_text(content)
    monkeypatch.setenv("AGENTCC_CONNECTOR_CATALOG_PATH", str(own))
    response = auth_client.post(
        f"{AIRTABLE}add/",
        {"provider": "pat", "credential": {"value": KEY}},
        format="json",
    )
    assert response.status_code == 503, response.content
    assert response.json()["code"] == "connector_catalog_unavailable"
    assert gateway.probes == [] and gateway.configs == []


@pytest.mark.django_db
def test_an_own_record_that_cannot_be_read_adds_nothing(
    auth_client,
    gateway,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    own = tmp_path / "own-catalog.json"
    provider = {**BOARD["providers"][0], "id": "pat", "transport": {}}
    write_catalog(
        own, [{"id": "airtable", "name": "Airtable", "providers": [provider]}]
    )
    monkeypatch.setenv("AGENTCC_CONNECTOR_CATALOG_PATH", str(own))
    response = auth_client.post(
        f"{AIRTABLE}add/",
        {"provider": "pat", "credential": {"value": KEY}},
        format="json",
    )
    assert response.status_code == 409
    assert response.json()["code"] == "connector_catalog_data_invalid"
    assert gateway.probes == [] and gateway.configs == []


@pytest.mark.django_db
def test_a_saved_sign_in_server_can_be_removed_and_set_up_again(
    auth_client,
    gateway,  # noqa: F811
    user,
):
    AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization,
        version=1,
        is_active=True,
        mcp={
            "enabled": True,
            "servers": {
                "airtable": {
                    "url": "https://mcp.airtable.com/mcp",
                    "transport": "http",
                    "catalog_ref": "airtable/mcp@1.2.0",
                }
            },
            "virtual_servers": {"default": _vs(4, "airtable")},
        },
    )
    oauth_app = {
        "mode": "per_user",
        "registration": "manual",
        "client_id": "synthetic-client",
        "client_secret": "synthetic-client-value",
    }
    found = discovery.Discovery(
        issuer="https://airtable.com",
        authorization_endpoint="https://airtable.com/oauth2/v1/authorize",
        token_endpoint="https://airtable.com/oauth2/v1/token",
        registration_endpoint=None,
        auth_methods=("client_secret_basic",),
    )
    with patch.object(discovery, "discover", return_value=found):
        blocked = auth_client.post(f"{AIRTABLE}oauth/", oauth_app, format="json")
        assert blocked.status_code == 409
        assert blocked.json()["code"] == "connector_already_configured"

        removed = auth_client.delete(f"{AIRTABLE}add/")
        assert removed.status_code == 200, removed.content

        configured = auth_client.post(f"{AIRTABLE}oauth/", oauth_app, format="json")
    assert configured.status_code == 201, configured.content
    assert configured.json()["result"]["configured"] is True


RUNTIME = "AGENTCC_CONNECTORS_RUNTIME_URL"
BRAVE = "/agentcc/connectors/apps/brave-search/add/"
BRAVE_KEY = {"provider": "futureagi-rest", "credential": {"value": KEY}}


@pytest.fixture
def brave(auth_client, tmp_path, monkeypatch, django_capture_on_commit_callbacks):
    """Add a connector that the deployment's own runtime at ``address`` serves."""
    _configure_test_catalog(tmp_path, monkeypatch)
    monkeypatch.delenv("AGENTCC_REST_CONNECTORS_RUNTIME_URL", raising=False)

    def send(address, **body):
        monkeypatch.setenv(RUNTIME, address)
        with django_capture_on_commit_callbacks(execute=True):
            return auth_client.post(BRAVE, {**BRAVE_KEY, **body}, format="json")

    return send


@pytest.mark.django_db
@pytest.mark.parametrize(
    "address",
    [
        "http://agentcc-connectors:8790",
        "http://connectors.internal.example:8790/",
        "http://10.1.2.3:8790",
        "http://[fd12:3456::1]:8790",
        "https://connectors.example.com",
    ],
)
def test_a_connector_of_the_own_runtime_is_reached_at_its_address(
    brave,
    gateway,  # noqa: F811
    address,
):
    response = brave(address)
    assert response.status_code == 201, response.content
    url = f"{address.rstrip('/')}/brave-search/mcp"
    assert _pushed(gateway)["servers"]["brave-search"]["url"] == url
    assert gateway.probes[0]["url"] == url


@pytest.mark.django_db
@pytest.mark.parametrize(
    "address",
    [
        "http://169.254.169.254:80",
        "http://[fd00:ec2::254]:80",
        "http://metadata.google.internal:80",
        "http://agentcc-connectors",
        "http://user@agentcc-connectors:8790",
        "http://agentcc-connectors:8790/base",
        "http://agentcc-connectors:8790?a=b",
        "http://agentcc-connectors:8790#a",
    ],
)
def test_another_runtime_address_is_refused(brave, gateway, address):  # noqa: F811
    response = brave(address)
    assert response.status_code == 409
    assert response.json()["code"] == "connector_kind_not_served"
    assert gateway.probes == [] and gateway.configs == []


@pytest.mark.django_db
def test_a_caller_cannot_choose_the_runtime(brave, gateway):  # noqa: F811
    values = {"connectorsHost": "other.example.com"}
    response = brave("http://agentcc-connectors:8790", url_variables=values)
    assert response.status_code == 400
    assert response.json()["code"] == "url_variable_unknown"
    assert gateway.probes == [] and gateway.configs == []


@pytest.mark.django_db
def test_a_runtime_the_gateway_does_not_know_saves_nothing(brave, gateway):  # noqa: F811
    refused = {"ok": False, "error": "egress_refused"}
    with patch(PROBE, side_effect=[refused]):
        response = brave("http://agentcc-connectors:8790")
    assert response.status_code == 502
    assert response.json()["code"] == "connector_tool_listing_failed"
    assert response.json()["result"].endswith("Nothing was saved.")
    assert gateway.configs == []


@pytest.mark.django_db
def test_signing_in_does_not_use_a_plain_http_runtime(
    auth_client,
    gateway,  # noqa: F811
    monkeypatch,
):
    monkeypatch.setenv(RUNTIME, "http://agentcc-connectors:8790")
    assert connector_k2.rest_runtime_url() == "http://agentcc-connectors:8790"
    assert connector_k2.runtime_url() is None
    response = auth_client.post(
        "/agentcc/connectors/apps/gmail/add/", {}, format="json"
    )
    assert response.json()["code"] == "connector_oauth_not_built"
    assert response.status_code == 409
    assert gateway.configs == []


GATEWAY_COPY = (
    Path(__file__).resolve().parents[3]
    / "agentcc-gateway/internal/server/testdata/added_connector.json"
)


def _declared(name, posture, read_only):
    return {
        "name": name,
        "title": name,
        "description": name,
        "posture": posture,
        "annotations": {
            "readOnlyHint": read_only,
            "destructiveHint": False,
            "idempotentHint": read_only,
            "openWorldHint": False,
        },
    }


BOARD = {
    "id": "board",
    "name": "Board",
    "providers": [
        {
            "id": "board-key",
            "version": "1.0.0",
            "kind": "vendor_mcp",
            "lifecycle": {"status": "active"},
            "transport": {"kind": "http", "url": "https://board.example.com/mcp"},
            "auth": {
                "kind": "api_key",
                "credentialParts": [
                    {
                        "name": "Authorization",
                        "in": "header",
                        "secret": True,
                        "prefix": "Bearer ",
                    }
                ],
            },
            # The provider also lists drop_board, which the record does not name.
            "tools": {
                "defaultPosture": "deny",
                "source": "upstream_mcp",
                "items": [
                    _declared("list_items", "auto", read_only=True),
                    _declared("create_item", "ask", read_only=False),
                ],
            },
        }
    ],
}


@pytest.mark.django_db
def test_the_gateway_tests_run_the_config_an_add_pushes(
    auth_client,
    gateway,  # noqa: F811
    tmp_path,
    monkeypatch,
    django_capture_on_commit_callbacks,
):
    """The gateway's own tests call this connector's tools from the same file."""
    catalog = tmp_path / "catalog.json"
    write_catalog(catalog, [BOARD])
    monkeypatch.setenv("AGENTCC_CONNECTOR_CATALOG_PATH", str(catalog))
    listing = tool_listing(
        "list_items", writes=("create_item", "drop_board"), revision=""
    )
    with (
        patch(PROBE, return_value=listing),
        django_capture_on_commit_callbacks(execute=True),
    ):
        response = auth_client.post(
            "/agentcc/connectors/apps/board/add/",
            {"provider": "board-key", "credential": {"value": KEY}},
            format="json",
        )
    assert response.status_code == 201, response.json()
    mcp = copy.deepcopy(_pushed(gateway))
    own = mcp["virtual_servers"]["board"]
    assert own["id"].startswith("vs_")
    own["id"] = "vs_01M4ZEB9E0J3AADR85Z4T4429X"
    default_vs = mcp["virtual_servers"].pop("default")
    assert default_vs["id"].startswith("vs_")
    assert default_vs["title"] == DEFAULT_TITLE
    assert default_vs["description"] == DEFAULT_DESCRIPTION
    assert default_vs["members"] == ["board"]
    assert default_vs["tools"] == own["tools"]
    assert default_vs["approval"] == own["approval"]
    assert default_vs["access"] == {
        "default_for_org": True,
        "rules": own["access"]["rules"],
    }
    assert mcp.pop("access") == {"default": "allow"}
    mcp["servers"]["board"]["credential"]["credential_id"] = "synthetic-id"
    assert json.loads(GATEWAY_COPY.read_text()) == {"mcp": mcp}


@pytest.mark.django_db
def test_removing_a_connector_drops_it_from_camel_case_virtual_servers(
    call,
    gateway,  # noqa: F811
    user,
):
    _save(
        user,
        {
            "servers": {
                "a": A,
                "tavily": {
                    "url": "https://tavily.example.test/mcp",
                    "transport": "http",
                    "catalog_ref": "tavily/tavily@1.0.0",
                },
            },
            "virtualServers": {
                "team": _vs(1, "a", "tavily", "tavily@v1"),
                "tavily": _vs(2, "tavily"),
            },
        },
    )

    response = call("delete")
    assert response.status_code == 200, response.content
    assert response.json()["result"]["removed_virtual_servers"] == ["tavily"]

    active = AgentccOrgConfig.no_workspace_objects.get(
        organization=user.organization, is_active=True
    )
    assert active.mcp["virtualServers"]["team"]["members"] == ["a"]
    assert "tavily" not in active.mcp["virtualServers"]
