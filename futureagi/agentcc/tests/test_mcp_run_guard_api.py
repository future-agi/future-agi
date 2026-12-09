"""The Console's org-scoped run guard bridge exercises the gateway HTTP client."""

import json
from urllib.parse import quote, unquote
from uuid import uuid4

import httpx
import pytest

from accounts.models import Organization
from accounts.models.audit_log import AuditLog, AuditScope
from accounts.models.organization_membership import OrganizationMembership
from agentcc.models import AgentccToolCall
from agentcc.permissions import GATEWAY_ADMIN_MESSAGE
from agentcc.services import gateway_client
from agentcc.tests.test_mcp_credentials import _member_client
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.integration

RUN_ID = "mcp.run-1"
ACTIONS = [("GET", "guard"), ("POST", "stop"), ("POST", "resume")]
AUDIT_ACTIONS = ("mcp_run_stop", "mcp_run_resume")


def _url(action, run_id=RUN_ID):
    return f"/agentcc/mcp/runs/{quote(run_id, safe='')}/{action}/"


def _seed_call(organization, run_id=RUN_ID, budget_scope=""):
    event_id = f"tc_{uuid4().hex}"
    AgentccToolCall.objects.create(
        organization=organization,
        event_id=event_id,
        tool_call_id=event_id,
        agent_run_id=run_id,
        budget_scope=budget_scope,
    )


def _audits():
    return AuditLog.no_workspace_objects.filter(action__in=AUDIT_ACTIONS)


@pytest.fixture
def run(organization):
    _seed_call(organization)
    return RUN_ID


@pytest.fixture
def gateway(monkeypatch, organization):
    class Gateway:
        calls = []
        error = None

        def handle(self, request):
            self.calls.append(request)
            if self.error is not None:
                return self.error(request)
            action = request.url.path.rsplit("/", 1)[1]
            raw_path = request.url.raw_path.decode().split("?", 1)[0]
            run_id = raw_path.split("/runs/", 1)[1].rsplit("/", 1)[0]
            run_id = unquote(run_id)
            body = json.loads(request.content) if request.content else {}
            return httpx.Response(
                200,
                json={
                    "org_id": str(organization.pk),
                    "run_id": run_id,
                    "stopped": action == "stop",
                    "stop_reason": (
                        body.get("reason", "stopped_by_admin")
                        if action == "stop"
                        else ""
                    ),
                    "calls": 0 if action == "resume" else 3,
                    "max_calls": 3,
                    "on_breach": "pause",
                    "paused": action == "guard",
                },
            )

    fake = Gateway()
    transport = httpx.MockTransport(fake.handle)
    real_client = httpx.Client
    monkeypatch.setattr(
        gateway_client, "AGENTCC_GATEWAY_INTERNAL_URL", "https://gw.example"
    )
    monkeypatch.setattr(gateway_client, "AGENTCC_ADMIN_TOKEN", "test-admin-token")
    monkeypatch.setattr(
        gateway_client.httpx,
        "Client",
        lambda **kwargs: real_client(transport=transport, **kwargs),
    )
    return fake


@pytest.mark.parametrize(("method", "action"), ACTIONS)
def test_member_cannot_access_run_guard(
    organization, workspace, run, gateway, method, action
):
    member = _member_client(organization, workspace)
    try:
        response = member.generic(method, _url(action, run))
    finally:
        member.stop_workspace_injection()

    assert response.status_code == 403, response.content
    assert response.json()["message"] == GATEWAY_ADMIN_MESSAGE
    assert gateway.calls == []
    assert not _audits().exists()


@pytest.mark.parametrize(("method", "action"), ACTIONS)
def test_a_run_from_another_org_is_not_found(auth_client, gateway, method, action):
    other_org = Organization.objects.create(name="Other MCP org")
    _seed_call(other_org)

    response = auth_client.generic(method, _url(action))

    assert response.status_code == 404, response.content
    assert response.json()["code"] == "not_found"
    assert gateway.calls == []
    assert not _audits().exists()


def test_owner_can_read_stop_and_resume_the_run(
    auth_client, organization, user, run, gateway
):
    state = {
        "org_id": str(organization.pk),
        "run_id": run,
        "stopped": False,
        "stop_reason": "",
        "calls": 3,
        "max_calls": 3,
        "on_breach": "pause",
        "paused": True,
    }
    read = auth_client.get(_url("guard", run))
    assert read.status_code == 200, read.content
    assert read.json() == state
    assert not _audits().exists()

    reason = "maintenance:check-1_a.b"
    stop = auth_client.post(_url("stop", run), {"reason": reason}, format="json")
    assert stop.status_code == 200, stop.content
    assert stop.json() == {
        **state,
        "stopped": True,
        "stop_reason": reason,
        "paused": False,
    }
    stopped = _audits().get(action="mcp_run_stop")

    resume = auth_client.post(_url("resume", run))
    assert resume.status_code == 200, resume.content
    assert resume.json() == {**state, "calls": 0, "paused": False}
    resumed = _audits().get(action="mcp_run_resume")

    assert stopped.target_id == resumed.target_id
    for row in (stopped, resumed):
        assert row.scope == AuditScope.ORGANIZATION
        assert row.organization_id == organization.pk
        assert row.actor_id == user.pk
        assert row.metadata["run_id"] == run
    assert [(req.method, req.url.path) for req in gateway.calls] == [
        (method, f"/-/orgs/{organization.pk}/runs/{run}/{action}")
        for method, action in ACTIONS
    ]
    assert all(req.url.host == "gw.example" for req in gateway.calls)
    assert all(
        req.headers["Authorization"] == "Bearer test-admin-token"
        for req in gateway.calls
    )
    assert json.loads(gateway.calls[1].content) == {"reason": reason}
    assert gateway.calls[2].content == b""


def test_admin_can_stop_without_a_body(auth_client, user, organization, run, gateway):
    OrganizationMembership.no_workspace_objects.filter(
        user=user, organization=organization
    ).update(role=OrganizationRoles.ADMIN, level=Level.ADMIN)
    response = auth_client.post(_url("stop", run))

    assert response.status_code == 200, response.content
    assert response.json()["stop_reason"] == "stopped_by_admin"
    assert len(gateway.calls) == 1
    assert gateway.calls[0].content == b""


@pytest.mark.parametrize(
    ("run_id", "encoded"),
    [("team/review@agent:1", "team%2Freview%40agent%3A1"), ("..", "%2E%2E")],
)
def test_run_id_stays_one_gateway_path_parameter(
    auth_client, organization, gateway, run_id, encoded
):
    _seed_call(organization, run_id)

    response = auth_client.get(f"/agentcc/mcp/runs/{encoded}/guard/")

    assert response.status_code == 200, response.content
    assert response.json()["run_id"] == run_id
    [request] = gateway.calls
    assert (
        request.url.raw_path
        == f"/-/orgs/{organization.pk}/runs/{encoded}/guard".encode()
    )


@pytest.mark.parametrize(("run_id", "encoded"), [(".", "%2E"), ("..", "%2E%2E")])
def test_browser_safe_dot_alias_resolves_to_exact_run(
    auth_client, organization, gateway, run_id, encoded
):
    path = f"/agentcc/mcp/runs/~{run_id}/guard/"
    _seed_call(organization, f"~{run_id}")
    assert auth_client.get(path).status_code == 404
    assert gateway.calls == []

    _seed_call(organization, run_id)
    response = auth_client.get(path)
    assert response.status_code == 200, response.content
    assert response.json()["run_id"] == run_id
    [request] = gateway.calls
    assert request.url.raw_path == (
        f"/-/orgs/{organization.pk}/runs/{encoded}/guard".encode()
    )


@pytest.mark.parametrize(
    "body",
    [
        {"reason": "has a space"},
        {"reason": "line\n"},
        {"reason": "a" * 65},
        {"reason": 1},
        {"reason": None},
        {"org_id": "not-a-request-field"},
        ["not an object"],
    ],
)
def test_invalid_stop_body_is_refused_before_gateway(auth_client, run, gateway, body):
    response = auth_client.post(_url("stop", run), body, format="json")

    assert response.status_code == 400, response.content
    assert gateway.calls == []
    assert not _audits().exists()


@pytest.mark.parametrize(
    "body", [b"null", b'{"reason": "first", "reason": "second"}', b'{"reason":']
)
def test_invalid_stop_json_is_refused_before_gateway(auth_client, run, gateway, body):
    response = auth_client.post(
        _url("stop", run), body, content_type="application/json"
    )

    assert response.status_code == 400, response.content
    assert gateway.calls == []
    assert not _audits().exists()


@pytest.mark.parametrize(
    "mode", ["offline", "proxy", "status", "malformed", "wrong_run"]
)
def test_gateway_failure_is_typed_and_sanitized(auth_client, run, gateway, mode):
    def error(request):
        if mode == "offline":
            raise httpx.ConnectError("private gateway diagnostic", request=request)
        if mode == "proxy":
            raise httpx.ProxyError("private gateway diagnostic", request=request)
        if mode == "status":
            return httpx.Response(
                503, json={"error": {"message": "private gateway diagnostic"}}
            )
        if mode == "wrong_run":
            return httpx.Response(200, json={"run_id": "private gateway diagnostic"})
        return httpx.Response(200, content=b"private gateway diagnostic")

    gateway.error = error
    response = auth_client.post(_url("resume", run))

    assert response.status_code == 502, response.content
    assert response.json()["code"] == "gateway_unreachable"
    assert response.json()["message"]
    assert b"private gateway diagnostic" not in response.content
    assert len(gateway.calls) == 1
    assert not _audits().exists()


SCOPE = "team-scope:budget-1"


def _gateway_runs(gateway, organization):
    prefix = f"/-/orgs/{organization.pk}/runs/"
    return [
        unquote(req.url.raw_path.decode().split("?", 1)[0])[len(prefix) :]
        for req in gateway.calls
    ]


@pytest.mark.parametrize("path_id", [RUN_ID, SCOPE])
def test_a_scoped_run_is_guarded_by_its_budget_scope(
    auth_client, organization, user, gateway, path_id
):
    # The gateway keys a run's guard by its budget scope, else its run id,
    # and its refusals name the scope in the resume path.
    _seed_call(organization, RUN_ID, budget_scope=SCOPE)

    for method, action in ACTIONS:
        response = auth_client.generic(method, _url(action, path_id))
        assert response.status_code == 200, response.content
        assert response.json()["run_id"] == path_id

    assert _gateway_runs(gateway, organization) == [
        f"{SCOPE}/{action}" for _, action in ACTIONS
    ]
    rows = list(_audits().order_by("created_at"))
    assert [row.action for row in rows] == list(AUDIT_ACTIONS)
    assert rows[0].target_id == rows[1].target_id
    for row in rows:
        assert row.metadata == {"run_id": path_id, "run_scope": SCOPE}


def test_a_run_without_a_budget_scope_is_guarded_by_its_run_id(
    auth_client, organization, gateway
):
    _seed_call(organization, RUN_ID)

    response = auth_client.post(_url("stop", RUN_ID))

    assert response.status_code == 200, response.content
    assert _gateway_runs(gateway, organization) == [f"{RUN_ID}/stop"]
    assert _audits().get().metadata == {"run_id": RUN_ID, "run_scope": RUN_ID}


@pytest.mark.parametrize(("method", "action"), ACTIONS)
def test_a_run_id_in_two_scopes_is_refused_without_a_gateway_call(
    auth_client, organization, gateway, method, action
):
    _seed_call(organization, RUN_ID, budget_scope=SCOPE)
    _seed_call(organization, RUN_ID, budget_scope="team-scope:budget-2")

    response = auth_client.generic(method, _url(action, RUN_ID))

    assert response.status_code == 409, response.content
    assert response.json()["code"] == "run_scope_ambiguous"
    assert response.json()["message"]
    assert gateway.calls == []
    assert not _audits().exists()


@pytest.mark.parametrize(("method", "action"), ACTIONS)
def test_a_scope_from_another_org_is_not_found(
    auth_client, organization, gateway, method, action
):
    other_org = Organization.objects.create(name="Other scoped MCP org")
    _seed_call(other_org, RUN_ID, budget_scope=SCOPE)

    for path_id in (RUN_ID, SCOPE):
        response = auth_client.generic(method, _url(action, path_id))
        assert response.status_code == 404, response.content
    assert gateway.calls == []
    assert not _audits().exists()


@pytest.mark.parametrize(("method", "action"), ACTIONS)
def test_member_cannot_access_a_scoped_run(
    organization, workspace, gateway, method, action
):
    _seed_call(organization, RUN_ID, budget_scope=SCOPE)
    member = _member_client(organization, workspace)
    try:
        response = member.generic(method, _url(action, SCOPE))
    finally:
        member.stop_workspace_injection()

    assert response.status_code == 403, response.content
    assert gateway.calls == []
    assert not _audits().exists()
