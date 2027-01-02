"""Gateway answers for an agent: why they are empty, and the range they cover."""

from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from agentcc.models import AgentccRequestLog
from agentcc.models.session import AgentccSession
from agentcc.tests.test_request_log_workspace_visibility import GLOBAL_ROLES, _actor
from agentcc.tests.test_request_log_workspace_visibility import (
    scope as scope,
)
from agentcc.views.analytics import AgentccAnalyticsViewSet
from mcp_server.api_executor import (
    APIExecutionError,
    DjangoAPIExecutor,
    MCPRequestContext,
)
from mcp_server.generated_registry import registry
from tfc.tests.published_contract import assert_documented

pytestmark = pytest.mark.django_db
TOOLS = [
    "get_gateway_analytics",
    "list_gateway_request_logs",
    "list_gateway_sessions",
    "list_guardrail_rules",
]


@pytest.fixture
def actor(scope):
    return _actor(scope.organization, *GLOBAL_ROLES[0])[0]


def _call(name, actor, scope, workspace, *, oauth):
    context = MCPRequestContext(
        actor,
        scope.organization,
        workspace,
        oauth_scopes=frozenset({"gateway"}) if oauth else None,
    )
    return DjangoAPIExecutor().execute_sync(registry.get(name), {}, context)


@pytest.mark.parametrize("name", TOOLS)
def test_an_empty_answer_says_where_the_traffic_is(scope, actor, name):
    AgentccSession.no_workspace_objects.create(
        organization=scope.organization, session_id="from-traffic"
    )

    note = _call(name, actor, scope, scope.empty, oauth=True)["note"]

    assert "shows only in the default workspace" in note
    assert "note" not in _call(name, actor, scope, scope.default, oauth=True)


@pytest.mark.parametrize("name", TOOLS)
def test_an_owner_with_an_organization_key_gets_the_note_only_for_sessions(
    scope, actor, name
):
    """Such a key reads every log of the organization, but not every session."""
    answer = _call(name, actor, scope, scope.empty, oauth=False)
    assert ("note" in answer) is (name == "list_gateway_sessions")


@pytest.mark.parametrize(
    "path",
    ["analytics/overview", "analytics/guardrail-rules", "sessions", "request-logs"],
)
def test_the_web_app_answer_has_no_note(scope, auth_client, path):
    auth_client.set_workspace(scope.empty)
    response = auth_client.get(f"/agentcc/{path}/")
    assert response.status_code == 200, response.content
    body = response.json()
    assert "note" not in body and "note" not in body.get("result", {})


def test_guardrail_rules_still_answer_when_paging_inputs_are_sent(auth_client):
    # The tool offers the range only; the web app may send these.
    plain = auth_client.get("/agentcc/analytics/guardrail-rules/")
    for sent in (
        {"page": 1},
        {"limit": 5},
        {"granularity": "hour"},
        {"page": 1, "limit": 5, "granularity": "day"},
    ):
        response = auth_client.get("/agentcc/analytics/guardrail-rules/", sent)
        assert response.status_code == 200, (sent, response.content)
        assert response.json()["result"] == plain.json()["result"]


def test_guardrail_rules_answer_what_the_contract_says(auth_client, user):
    AgentccRequestLog.no_workspace_objects.create(
        organization=user.organization,
        request_id="two-rules",
        started_at=timezone.now() - timedelta(hours=1),
        guardrail_triggered=True,
        guardrail_results=[
            {"name": "pii", "action": "block", "latency_ms": 12.5},
            {"name": "injection", "action": "warn"},
        ],
    )
    response = auth_client.get("/agentcc/analytics/guardrail-rules/")
    rows = {row["rule"]: row for row in response.json()["result"]["rules"]}
    assert rows["pii"]["avg_latency_ms"] == 12.5
    assert rows["injection"]["avg_latency_ms"] is None
    assert_documented("get", "/agentcc/analytics/guardrail-rules/", response)


def test_guardrail_rules_cover_the_asked_range_and_refuse_an_agent_a_wrong_one(
    auth_client, user, workspace
):
    for request_id, rule, age in (("today", "pii", 1), ("last-week", "injection", 96)):
        AgentccRequestLog.no_workspace_objects.create(
            organization=user.organization,
            request_id=request_id,
            started_at=timezone.now() - timedelta(hours=age),
            guardrail_triggered=True,
            guardrail_results=[{"name": rule, "action": "block"}],
        )

    def rules(**params):
        response = auth_client.get("/agentcc/analytics/guardrail-rules/", params)
        assert response.status_code == 200, response.content
        return {row["rule"] for row in response.json()["result"]["rules"]}

    week_ago = (timezone.now() - timedelta(days=7)).isoformat()
    assert rules() == {"pii"}
    assert rules(start=week_ago) == {"pii", "injection"}

    # An agent would take the answer for the last 24 hours as the one it asked for.
    # The web app and direct callers keep that answer.
    view = AgentccAnalyticsViewSet.as_view({"get": "guardrail_rules"})
    for wrong in ({"start": "monday"}, {"end": "monday"}):
        request = APIRequestFactory().get("/", wrong)
        request.organization, request.workspace = user.organization, workspace
        request.mcp_response = True
        force_authenticate(request, user=user)
        assert view(request).status_code == 400, wrong
        assert rules(**wrong) == {"pii"}, wrong
    assert rules(start="") == {"pii"}
    assert rules(api_key_id="k" * 300) == set()


def test_the_guardrail_tool_takes_a_range_and_a_key_and_no_page(scope, actor):
    tool = registry.get("list_guardrail_rules")
    assert set(tool.input_schema["properties"]) == {"start", "end", "api_key_id"}

    for request_id, rule, key, age in (
        ("today", "pii", "key-a", 1),
        ("other-key", "secrets", "key-b", 1),
        ("last-week", "injection", "key-a", 96),
    ):
        AgentccRequestLog.no_workspace_objects.create(
            organization=scope.organization,
            workspace=scope.default,
            request_id=request_id,
            api_key_id=key,
            started_at=timezone.now() - timedelta(hours=age),
            guardrail_triggered=True,
            guardrail_results=[{"name": rule, "action": "block"}],
        )

    def rules(**arguments):
        context = MCPRequestContext(actor, scope.organization, scope.default)
        answer = DjangoAPIExecutor().execute_sync(tool, arguments, context)
        return {row["rule"] for row in answer["rules"]}

    now = timezone.now()
    week_ago, two_days_ago = (
        (now - timedelta(days=days)).isoformat() for days in (7, 2)
    )
    assert rules() == {"pii", "secrets"}
    assert rules(api_key_id="key-a") == {"pii"}
    assert rules(start=week_ago, end=two_days_ago) == {"injection"}
    for name in ("page", "limit"):
        with pytest.raises(
            APIExecutionError, match=f"list_guardrail_rules has no input {name}"
        ):
            rules(**{name: 1})
