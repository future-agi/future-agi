"""The MCP page's resource and prompt lists and its tool test: each asks the
gateway for the caller's own organization, and shows only its own servers."""

import json

import pytest

from agentcc.models import AgentccOrgConfig
from agentcc.services.gateway_client import GatewayClient, GatewayClientError

pytestmark = [pytest.mark.integration, pytest.mark.api, pytest.mark.django_db]

BASE = "/agentcc/gateways/default"
SERVERS = {
    "docs": {"url": "https://docs.example/mcp"},
    "tavily": {
        "url": "https://mcp.tavily.com/mcp/",
        "catalog_ref": "tavily/api-key@1.0.1",
    },
}
# As the gateway answers (AdminResources, AdminPrompts, AdminTools).
RESOURCES = {
    "resources": [
        {
            "uri": "file:///readme.md",
            "name": "Readme",
            "mimeType": "text/markdown",
            "server_id": "docs",
        },
        {"uri": "file:///ops.md", "name": "Ops", "server_id": "operator-server"},
    ]
}
PROMPTS = {
    "prompts": [
        {
            "name": "greet",
            "arguments": [{"name": "who", "required": True}],
            "server_id": "docs",
        },
        {"name": "internal", "server_id": "operator-server"},
    ]
}
TOOLS = {
    "tools": [
        {"name": "docs__search", "server_id": "docs"},
        {"name": "tavily__search", "server_id": "tavily"},
        {"name": "ops__restart", "server_id": "operator-server"},
    ]
}
ANSWER = {
    "content": [{"type": "text", "text": "found it"}],
    "is_error": False,
    "duration_ms": 12.5,
    "guardrail_pre": "pass",
    "guardrail_post": "pass",
    "server": "docs",
    "server_id": "docs",
}


@pytest.fixture
def org(user):
    AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization,
        version=1,
        is_active=True,
        mcp={
            "enabled": True,
            "servers": SERVERS,
            "virtual_servers": {"tavily": {"id": "vs-tavily", "members": ["tavily"]}},
        },
    )
    return user.organization


@pytest.fixture
def gateway(monkeypatch):
    """The gateway's HTTP answers by path; the requests it got."""
    answers = {
        "/-/mcp/status": {"enabled": True, "org_enabled": True, "servers": []},
        "/-/mcp/resources": RESOURCES,
        "/-/mcp/prompts": PROMPTS,
        "/-/mcp/tools": TOOLS,
        "/-/mcp/test": ANSWER,
    }
    calls = []

    def request(self, method, path, params=None, json_body=None, **_):
        calls.append((method, path, params or json_body))
        answer = answers[path]
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(GatewayClient, "_request", request)
    return type("Gateway", (), {"answers": answers, "calls": calls})


@pytest.mark.parametrize(
    ("kind", "shown"),
    [
        ("resources", RESOURCES["resources"][:1]),
        ("prompts", PROMPTS["prompts"][:1]),
    ],
)
def test_the_lists_hold_what_the_orgs_servers_offer(
    auth_client, org, gateway, kind, shown
):
    response = auth_client.get(f"{BASE}/mcp-{kind}/")
    assert response.status_code == 200
    assert response.json()["result"] == shown
    assert gateway.calls == [("GET", f"/-/mcp/{kind}", {"org_id": str(org.id)})]


@pytest.mark.parametrize("kind", ["resources", "prompts"])
def test_a_failed_read_is_not_an_empty_list(auth_client, org, gateway, kind):
    gateway.answers[f"/-/mcp/{kind}"] = GatewayClientError(
        "Gateway returned 503: secret-detail", status_code=503
    )
    response = auth_client.get(f"{BASE}/mcp-{kind}/")
    assert response.status_code == 503
    assert "secret-detail" not in response.content.decode()


@pytest.mark.parametrize("kind", ["resources", "prompts"])
def test_nothing_is_asked_while_mcp_is_off(auth_client, org, gateway, kind):
    config = AgentccOrgConfig.no_workspace_objects.get(organization=org)
    config.mcp = {**config.mcp, "enabled": False}
    config.save()
    response = auth_client.get(f"{BASE}/mcp-{kind}/")
    assert response.json()["result"] == []
    assert gateway.calls == []


def _run(client, name, **arguments):
    return client.post(
        f"{BASE}/test-mcp-tool/", {"name": name, "arguments": arguments}, format="json"
    )


def test_a_tool_runs_and_its_answer_is_shown(auth_client, org, gateway):
    response = _run(auth_client, "docs__search", q="plans")
    assert response.status_code == 200, response.content
    assert response.json()["result"] == {
        k: v for k, v in ANSWER.items() if k != "server_id"
    }
    assert gateway.calls[-1] == (
        "POST",
        "/-/mcp/test",
        {
            "org_id": str(org.id),
            "name": "docs__search",
            "arguments": {"q": "plans"},
            "test_run": True,
        },
    )


def test_a_connectors_tool_runs_under_its_own_rules(auth_client, org, gateway):
    assert _run(auth_client, "tavily__search").status_code == 200
    assert gateway.calls[-1][2]["vs"] == "vs-tavily"


@pytest.mark.parametrize("name", ["ops__restart", "docs__unknown"])
def test_a_tool_that_is_not_the_orgs_is_never_called(auth_client, org, gateway, name):
    response = _run(auth_client, name)
    assert response.status_code == 404
    assert response.json()["code"] == "mcp_tool_not_found"
    assert [path for _, path, _ in gateway.calls] == [
        "/-/mcp/status",
        "/-/mcp/tools",
    ]


@pytest.mark.parametrize(
    ("answer", "status", "code"),
    [
        (
            {"is_error": False, "code": "approval_required", "error": "x"},
            403,
            "mcp_approval_required",
        ),
        (
            {
                "is_error": False,
                "code": "tool_denied",
                "rule": "access.default",
                "error": "x",
            },
            403,
            "mcp_access_default_deny",
        ),
    ],
)
def test_a_refusal_says_why(auth_client, org, gateway, answer, status, code):
    gateway.answers["/-/mcp/test"] = answer
    response = _run(auth_client, "docs__search")
    assert response.status_code == status
    assert response.json()["code"] == code


def test_a_tools_own_error_is_passed_on(auth_client, org, gateway):
    failed = {"is_error": True, "error": "no such page", "code": "upstream_error"}
    gateway.answers["/-/mcp/test"] = failed
    response = _run(auth_client, "docs__search")
    assert response.status_code == 200
    result = response.json()["result"]
    assert result["is_error"] is True
    assert result["code"] == "mcp_run_unconfirmed"
    assert "no such page" not in result["error"]


def test_an_unanswered_call_is_not_a_success(auth_client, org, gateway):
    gateway.answers["/-/mcp/test"] = GatewayClientError("Gateway request timed out")
    response = _run(auth_client, "docs__search")
    assert response.status_code == 200
    result = response.json()["result"]
    assert result["is_error"] is True
    assert result["code"] == "mcp_run_unconfirmed"
    assert "content" not in json.dumps(result)
