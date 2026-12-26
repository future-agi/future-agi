"""Try a tool (``test-mcp-tool/``): who may run a tool, through which rules, how
often it is sent, and what the caller is told.

The gateway is faked at its HTTP transport, so the real client, its timeouts and
its error mapping run. ``Gateway.runs`` is what the gateway was asked to run.
"""

import json
from functools import partial
from unittest.mock import patch

import httpx
import pytest

from accounts.models import AuditLog, Organization
from accounts.models.audit_log import AuditAction
from accounts.permissions import RefusesSupportSession
from accounts.tests.test_rbac_regressions import (
    _jwt_client,
    _make_workspace_user,
    _member_client,
)
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.serializers.contracts import GatewayMCPToolTestResultSerializer
from agentcc.services.mcp_admin import TOOL_RUN_TIMEOUT
from agentcc.views.gateway import AgentccGatewayViewSet
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = [pytest.mark.integration, pytest.mark.api]

URL = "/agentcc/gateways/default/test-mcp-tool/"
UNCONFIRMED = "The tool may still have run. Check before you try again."
ORG_STATUS = {"enabled": True, "org_enabled": True, "servers": []}
# The status of a gateway that has only the operator's playground on the route.
OPERATOR_STATUS = {"enabled": True, "sessions": 0, "tools": 1, "servers": []}
SERVERS = {
    "docs": {"url": "https://docs.example/mcp"},
    "tracker": {
        "url": "https://tracker.example/mcp",
        "catalog_ref": "tracker/tracker@1.0.0",
    },
}
VIRTUAL_SERVERS = {
    "all": {"id": "vs_all", "members": ["docs"]},
    "tracker": {"id": "vs_tracker", "members": ["tracker"]},
}
TOOLS = [
    {"name": "docs__search", "server_id": "docs"},
    {"name": "tracker__create", "server_id": "tracker"},
    # Another organization's server, as a gateway must never list it.
    {"name": "other__secrets", "server_id": "other"},
    {"name": "docs__twice", "server_id": "docs"},
    {"name": "docs__twice", "server_id": "tracker"},
]
GOOD_RUN = {
    "content": [{"type": "text", "text": "2 articles"}],
    "is_error": False,
    "duration_ms": 12.5,
    "guardrail_pre": "pass",
    "guardrail_post": "pass",
    "server": "docs",
    "server_id": "docs",
}


class Gateway:
    """The gateway's MCP admin routes: a JSON body, a (status, body) pair, or an
    exception that the transport raises."""

    def __init__(self):
        self.status = ORG_STATUS
        self.tools = {"tools": TOOLS}
        self.run = GOOD_RUN
        self.runs = []
        self.timeouts = []

    def __call__(self, request):
        answer = {
            ("GET", "/-/mcp/status"): self.status,
            ("GET", "/-/mcp/tools"): self.tools,
            ("POST", "/-/mcp/test"): self.run,
        }[(request.method, request.url.path)]
        if request.method == "POST":
            self.runs.append(json.loads(request.content))
            self.timeouts.append(request.extensions["timeout"]["read"])
        else:
            assert request.url.params["org_id"]
        if isinstance(answer, Exception):
            raise answer
        code, body = answer if isinstance(answer, tuple) else (200, answer)
        if isinstance(body, str):
            return httpx.Response(code, text=body)
        return httpx.Response(code, json=body)


@pytest.fixture
def gateway():
    fake = Gateway()
    client = partial(httpx.Client, transport=httpx.MockTransport(fake))
    with patch("agentcc.services.gateway_client.httpx.Client", client):
        yield fake


@pytest.fixture
def config(user):
    return AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization,
        version=1,
        is_active=True,
        mcp={
            "enabled": True,
            "servers": SERVERS,
            "virtual_servers": VIRTUAL_SERVERS,
        },
    )


def run(client, name="docs__search", arguments=None):
    return client.post(URL, {"name": name, "arguments": arguments or {}}, format="json")


def refused(response, status, code):
    """The body of a refusal: an error with a code, so nothing ran."""
    body = response.json()
    assert (response.status_code, body["code"]) == (status, code), body
    return body


def recorded(organization):
    return AuditLog.objects.filter(
        organization=organization, action=AuditAction.MCP_TOOL_RUN_STARTED
    )


def test_an_admin_runs_a_tool_once_for_the_sessions_organization(
    auth_client, user, config, gateway
):
    response = run(auth_client, arguments={"query": "refund"})
    assert response.status_code == 200, response.json()
    result = response.json()["result"]
    assert result == {k: v for k, v in GOOD_RUN.items() if k != "server_id"}
    GatewayMCPToolTestResultSerializer(data=result).is_valid(raise_exception=True)
    assert gateway.runs == [
        {
            "org_id": str(user.organization_id),
            "name": "docs__search",
            "arguments": {"query": "refund"},
            "test_run": True,
        }
    ]
    assert gateway.timeouts == [TOOL_RUN_TIMEOUT]


def test_a_tool_that_returns_nothing_is_a_good_run(auth_client, config, gateway):
    gateway.run = {"is_error": False, "duration_ms": 1.0}
    assert run(auth_client).json()["result"] == {
        "content": [],
        "is_error": False,
        "duration_ms": 1.0,
    }


def test_a_member_cannot_run_a_tool(organization, workspace, config, gateway):
    response = run(_member_client(organization, workspace))
    assert response.status_code == 403
    assert gateway.runs == []
    assert not recorded(organization).exists()


def test_a_key_of_one_workspace_cannot_run_a_tool(auth_client, config, gateway):
    with patch("agentcc.views.gateway._is_workspace_bound_key", return_value=True):
        assert run(auth_client).status_code == 403
    assert gateway.runs == []


def test_a_support_session_cannot_run_a_tool():
    view = AgentccGatewayViewSet()
    view.action = "test_mcp_tool"
    assert RefusesSupportSession in {type(p) for p in view.get_permissions()}


@pytest.mark.parametrize("value", [True, False])
def test_the_test_run_mark_is_never_taken_from_the_request(
    auth_client, config, gateway, value
):
    response = auth_client.post(
        URL,
        {"name": "docs__search", "arguments": {}, "test_run": value},
        format="json",
    )
    assert response.status_code == 400
    assert gateway.runs == []


def test_the_organization_is_never_taken_from_the_request(auth_client, config, gateway):
    other = Organization.objects.create(name="Other organization")
    response = auth_client.post(
        URL,
        {"name": "docs__search", "arguments": {}, "org_id": str(other.id)},
        format="json",
    )
    assert response.status_code == 400
    assert gateway.runs == []


@pytest.mark.parametrize(
    "mcp",
    [
        {},
        {"enabled": False, "servers": SERVERS},
        {"servers": SERVERS},
        {"enabled": True, "servers": {}},
    ],
)
def test_mcp_must_be_on_for_the_organization(auth_client, config, gateway, mcp):
    config.mcp = mcp
    config.save()
    refused(run(auth_client), 400, "mcp_off_for_organization")
    assert gateway.runs == []


@pytest.mark.parametrize(
    ("answer", "status", "code"),
    [
        # Another gateway version: it would run an operator's tool of this name.
        (OPERATOR_STATUS, 400, "gateway_not_org_scoped"),
        ({"ok": True}, 400, "gateway_not_org_scoped"),
        ({**ORG_STATUS, "org_enabled": False}, 400, "mcp_off_for_organization"),
        ({**ORG_STATUS, "org_enabled": "yes"}, 503, "gateway_unreachable"),
        ({**ORG_STATUS, "enabled": None}, 503, "gateway_unreachable"),
        ([], 503, "gateway_unreachable"),
        ("<html>secret-detail</html>", 503, "gateway_unreachable"),
        ((500, {"error": {"message": "secret-detail"}}), 503, "gateway_unreachable"),
        (
            (404, {"error": {"code": "org_not_found"}}),
            503,
            "gateway_unreachable",
        ),
        ((404, {"error": {"code": "not_found"}}), 404, "gateway_mcp_disabled"),
        (httpx.ConnectError("secret-detail"), 503, "gateway_unreachable"),
        (httpx.ReadTimeout("secret-detail"), 503, "gateway_unreachable"),
        (httpx.RemoteProtocolError("secret-detail"), 503, "gateway_unreachable"),
    ],
)
def test_no_tool_is_sent_without_a_status_for_the_organization(
    auth_client, user, config, gateway, answer, status, code
):
    gateway.status = answer
    body = refused(run(auth_client), status, code)
    assert "secret-detail" not in json.dumps(body)
    assert gateway.runs == []
    assert not recorded(user.organization).exists()


@pytest.mark.parametrize("answer", [(500, "secret-detail"), {"tools": None}])
def test_no_tool_is_sent_without_the_tool_list(auth_client, config, gateway, answer):
    gateway.tools = answer
    body = refused(run(auth_client), 503, "gateway_unreachable")
    assert "secret-detail" not in json.dumps(body)
    assert gateway.runs == []


@pytest.mark.parametrize(
    ("name", "status", "code"),
    [
        ("docs__missing", 404, "mcp_tool_not_found"),
        # The same answer as an unknown name.
        ("other__secrets", 404, "mcp_tool_not_found"),
        ("docs__twice", 409, "mcp_tool_ambiguous"),
    ],
)
def test_a_name_that_is_not_one_tool_of_the_organization_is_not_sent(
    auth_client, user, config, gateway, name, status, code
):
    body = refused(run(auth_client, name), status, code)
    assert name not in body["message"]
    assert "tracker" not in body["message"]
    assert gateway.runs == []
    assert not recorded(user.organization).exists()


def test_two_tools_of_one_server_cannot_be_told_apart_by_its_name(
    auth_client, config, gateway
):
    twice = {"name": "docs__read_page", "server_id": "docs"}
    gateway.tools = {"tools": [twice, {**twice}]}
    body = refused(run(auth_client, "docs__read_page"), 409, "mcp_tool_ambiguous")
    assert "The server has to give one of them another name." in body["message"]
    assert "Rename one of the MCP servers" not in body["message"]
    assert gateway.runs == []


def test_a_connectors_tool_runs_through_its_own_virtual_server(
    auth_client, config, gateway
):
    assert run(auth_client, "tracker__create").status_code == 200
    assert [sent["vs"] for sent in gateway.runs] == ["vs_tracker"]


@pytest.mark.parametrize(
    "virtual_servers",
    [
        {},
        {"tracker": {"id": "vs_tracker", "members": ["docs"]}},
        {"tracker": {"members": ["tracker"]}},
        # Another virtual server has its own rules, not the connector's.
        {"all": {"id": "vs_all", "members": ["docs", "tracker"]}},
    ],
)
def test_a_connectors_tool_is_not_sent_without_its_virtual_server(
    auth_client, config, gateway, virtual_servers
):
    config.mcp = {**config.mcp, "virtual_servers": virtual_servers}
    config.save()
    refused(run(auth_client, "tracker__create"), 409, "mcp_connector_rules_missing")
    assert gateway.runs == []


@pytest.mark.parametrize(
    ("answer", "status", "code"),
    [
        (
            {"code": "tool_denied", "rule": "access.default"},
            403,
            "mcp_access_default_deny",
        ),
        ({"code": "tool_denied", "rule": "access.rules[0]"}, 403, "mcp_access_denied"),
        ({"code": "approval_required"}, 403, "mcp_approval_required"),
        ({"code": "tool_call_blocked"}, 403, "mcp_call_blocked"),
        ({"code": "tool_not_found"}, 404, "mcp_tool_not_found"),
        ({"code": "tool_not_found", "rule": "new.rule"}, 404, "mcp_tool_not_found"),
        ({"code": "tool_not_found", "rule": ["x"]}, 404, "mcp_tool_not_found"),
        # Not found, ambiguous or unreadable arguments: only the text says which.
        ({"code": ""}, 409, "mcp_run_refused"),
        ({}, 409, "mcp_run_refused"),
        ({"code": "tool_rate_limited"}, 409, "mcp_run_refused"),
    ],
)
def test_a_call_that_the_gateway_refuses_says_why_and_did_not_run(
    auth_client, config, gateway, answer, status, code
):
    gateway.run = {
        "is_error": False,
        "duration_ms": 0,
        "guardrail_pre": "skipped",
        "guardrail_post": "skipped",
        "error": "secret-detail",
        **answer,
    }
    body = refused(run(auth_client), status, code)
    assert "secret-detail" not in json.dumps(body)
    assert len(gateway.runs) == 1


@pytest.mark.parametrize(
    ("answer", "status", "code"),
    [
        (
            (404, {"error": {"code": "virtual_server_not_found", "message": "vs_x"}}),
            409,
            "mcp_run_refused",
        ),
        ((401, {"error": {"code": "unauthorized"}}), 409, "mcp_run_refused"),
        ((503, {"error": {"code": "policy_unavailable"}}), 409, "mcp_run_refused"),
        (httpx.ConnectError("secret-detail"), 503, "gateway_unreachable"),
        (httpx.ConnectTimeout("secret-detail"), 503, "gateway_unreachable"),
    ],
)
def test_a_call_that_no_gateway_ran_is_a_refusal(
    auth_client, config, gateway, answer, status, code
):
    gateway.run = answer
    body = refused(run(auth_client), status, code)
    assert "secret-detail" not in json.dumps(body)
    assert "vs_x" not in json.dumps(body)
    assert len(gateway.runs) == 1


def test_a_tools_own_error_is_its_result(auth_client, config, gateway):
    content = [{"type": "text", "text": "No such ticket"}]
    gateway.run = {**GOOD_RUN, "content": content, "is_error": True}
    response = run(auth_client)
    assert response.status_code == 200
    result = response.json()["result"]
    assert (result["is_error"], result["content"]) == (True, content)
    assert "code" not in result
    assert "error" not in result


@pytest.mark.parametrize(
    "answer",
    [
        httpx.ReadTimeout("secret-detail"),
        httpx.WriteTimeout("secret-detail"),
        httpx.ReadError("secret-detail"),
        httpx.RemoteProtocolError("secret-detail"),
        (502, "secret-detail"),
        (504, {"error": {"message": "secret-detail"}}),
        "secret-detail",
        [],
        {},
        {"content": [], "is_error": "false"},
        # The gateway's own timeout or lost connection to the MCP server.
        {"code": "upstream_error", "is_error": True, "error": "secret-detail"},
        # The MCP server answered that it limits calls.
        {"code": "upstream_rate_limited", "is_error": False, "error": "secret-detail"},
        {"code": ["secret-detail"], "is_error": False},
    ],
)
def test_an_unknown_outcome_is_not_a_failure_and_is_sent_once(
    auth_client, user, config, gateway, answer
):
    gateway.run = answer
    response = run(auth_client)
    assert response.status_code == 200, response.json()
    assert response.json()["result"] == {
        "is_error": True,
        "code": "mcp_run_unconfirmed",
        "error": UNCONFIRMED,
    }
    assert len(gateway.runs) == 1
    assert recorded(user.organization).count() == 1


@pytest.mark.parametrize(
    ("setting", "says"),
    [
        ("members", "{where} doesn't have this tool's server"),
        ("tools", "{where} leaves this tool out"),
        ("hidden", "through the API, as hidden in the virtual server's overrides"),
        ("own_name", "{where} gives this tool another name"),
        ("name_given", "{where} gives this tool's name to another tool"),
        # Of an older gateway, which says it for flat names and an account too, and a
        # reason that only a newer one knows.
        ("renamed", "{where} doesn't serve this tool under this name"),
        ("of_a_newer_gateway", "{where} doesn't serve this tool under this name"),
        ("name_taken", "a name that another tool has, or that the gateway keeps"),
        ("flat_names", "It can run here once Tool names is set to Prefixed"),
        ("account", "{where} has this tool's server only under an account"),
        ("naming", "{where} has flat names, and another tool has this name"),
        ("same_name", "The gateway doesn't tell capitals apart"),
        ("account_label", "an account label that the gateway can't use"),
    ],
)
def test_a_listed_tool_that_is_not_served_names_the_setting(
    auth_client, config, gateway, setting, says
):
    # The gateway holds a tool whose name another one had first.
    code = "tool_quarantined" if setting == "same_name" else "tool_not_found"
    gateway.run = {
        "code": code,
        "rule": f"virtual_server.{setting}",
        "is_error": False,
        "error": "secret-detail",
    }
    # A connector's tool goes through the connector's own virtual server.
    for tool, where in (
        ("docs__search", "Your organization's default virtual server"),
        ("tracker__create", "This connector's own virtual server"),
    ):
        body = refused(run(auth_client, tool), 409, "mcp_tool_not_served")
        assert says.format(where=where) in body["message"]
        assert "did not run" in body["message"] and "{" not in body["message"]
        assert "secret-detail" not in json.dumps(body)


def test_a_tool_that_is_held_for_review_names_the_page_where_it_is_accepted(
    auth_client, config, gateway
):
    gateway.run = {
        "code": "tool_quarantined",
        "rule": "tool_revisions",
        "is_error": False,
        "error": "secret-detail",
    }
    body = refused(run(auth_client), 409, "mcp_tool_not_served")
    page = "Connectors & MCP > Security & approvals > Tool trust"
    assert f"An Owner or Admin can accept it in {page}." in body["message"]
    # Also true of a tool that nobody ever accepted.
    assert "no admin has accepted it as it is now" in body["message"]
    # An older gateway does not say which of the two it is.
    del gateway.run["rule"]
    body = refused(run(auth_client), 409, "mcp_run_refused")
    assert "secret-detail" not in json.dumps(body)


@pytest.mark.parametrize(
    ("rule", "named"),
    [("access.rules[0]", " (access.rules[0])"), (None, ""), ("", ""), ([1], "")],
)
def test_an_access_rule_is_named_only_when_the_gateway_names_it(
    auth_client, config, gateway, rule, named
):
    gateway.run = {"code": "tool_denied", "rule": rule, "is_error": False}
    body = refused(run(auth_client), 403, "mcp_access_denied")
    assert body["message"] == (
        f"An access rule of your organization refused this tool{named}. "
        "The tool did not run."
    )


def test_a_result_that_a_guardrail_withholds_still_says_that_the_tool_ran(
    auth_client, config, gateway
):
    gateway.run = {
        "code": "tool_result_blocked",
        "is_error": True,
        "error": "secret-detail",
    }
    result = run(auth_client).json()["result"]
    assert result == {
        "is_error": True,
        "code": "mcp_result_withheld",
        "error": "The tool ran, but the gateway withheld its result.",
    }
    GatewayMCPToolTestResultSerializer(data=result).is_valid(raise_exception=True)


def test_the_audit_log_names_the_user_the_server_and_the_tool_only(
    organization, workspace, config, gateway
):
    gateway.run = {
        **GOOD_RUN,
        "content": [{"type": "text", "text": "secret-result"}],
    }
    admin = _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
        prefix="tool-admin",
    )
    response = run(
        _jwt_client(admin, organization, workspace),
        arguments={"query": "secret-argument"},
    )
    assert response.status_code == 200, response.json()
    entry = recorded(organization).get()
    assert entry.actor == admin
    assert (entry.scope, entry.target_id) == ("organization", organization.id)
    assert entry.changes == {}
    assert entry.metadata == {"server_id": "docs", "tool": "docs__search"}


def test_the_audit_entry_is_written_before_the_call(auth_client, user, config, gateway):
    recorded_at_the_call = []

    class Runs(list):
        def append(self, body):
            recorded_at_the_call.append(recorded(user.organization).get().actor_id)
            super().append(body)

    gateway.runs = Runs()
    assert run(auth_client).status_code == 200
    assert recorded_at_the_call == [user.id]


def test_a_run_that_cannot_be_recorded_is_not_sent(auth_client, config, gateway):
    with patch(
        "accounts.models.audit_log.AuditLog.objects.create",
        side_effect=RuntimeError("no database"),
    ):
        refused(run(auth_client), 503, "mcp_run_not_recorded")
    assert gateway.runs == []
