"""DB, API, tenancy, audit, and error-boundary tests for MCP run guard."""

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.db import DatabaseError, connection
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models import Organization, User
from accounts.models.audit_log import AuditLog
from accounts.models.organization_membership import OrganizationMembership
from agentcc.models import AgentccRequestLog, AgentccToolCall
from agentcc.services.gateway_client import GatewayClientError
from agentcc.views.mcp_run_guard import (
    MCPRunGuardView,
    MCPRunResumeView,
    MCPRunStopView,
    _scopes_in,
)
from tfc.constants.levels import Level

pytestmark = pytest.mark.django_db


def _make_org_and_user(
    slug: str, level: int = Level.ADMIN
) -> tuple[Organization, User]:
    org = Organization.objects.create(name=f"Org {slug}")
    user = User.objects.create_user(
        email=f"{slug}@example.com",
        password="test-password-123",
        organization=org,
    )
    OrganizationMembership.objects.create(organization=org, user=user, level=level)
    return org, user


def _seed_run(
    org: Organization,
    event_id: str,
    *,
    run_id: str = "run-guard-1",
    budget_scope: str = "",
) -> AgentccToolCall:
    return AgentccToolCall.objects.create(
        organization=org,
        event_id=event_id,
        tool_call_id=f"tc-{event_id}",
        request_id=f"req-{event_id}",
        agent_run_id=run_id,
        budget_scope=budget_scope,
        server_id="srv-1",
        tool="search",
        upstream_tool="search",
        outcome="success",
        started_at=datetime.now(UTC),
    )


def _state(
    org: Organization, run_id: str, *, stopped: bool = False, stop_reason: str = ""
):
    return {
        "org_id": str(org.pk),
        "run_id": run_id,
        "stopped": stopped,
        "stop_reason": stop_reason,
        "calls": 3,
        "max_calls": 10,
        "on_breach": "stop",
        "paused": False,
    }


def test_run_guard_read_stop_resume_and_audit():
    org, admin = _make_org_and_user("rg-main", level=Level.ADMIN)
    _seed_run(org, "evt-rg-1", run_id="run-1")

    client = MagicMock()
    client.get_run_guard.return_value = _state(org, "run-1")
    client.stop_run.return_value = _state(
        org, "run-1", stopped=True, stop_reason="operator_halt"
    )
    client.resume_run.return_value = _state(org, "run-1", stopped=False)

    factory = APIRequestFactory()
    with patch("agentcc.views.mcp_run_guard.get_gateway_client", return_value=client):
        get_req = factory.get("/agentcc/mcp/runs/run-1/guard/")
        get_req.organization = org
        force_authenticate(get_req, user=admin)
        get_resp = MCPRunGuardView.as_view()(get_req, run_id="run-1")
        assert get_resp.status_code == 200
        assert get_resp["Cache-Control"] == "no-store"
        assert get_resp.data["calls"] == 3

        stop_req = factory.post(
            "/agentcc/mcp/runs/run-1/stop/",
            {"reason": "operator_halt"},
            format="json",
        )
        stop_req.organization = org
        force_authenticate(stop_req, user=admin)
        stop_resp = MCPRunStopView.as_view()(stop_req, run_id="run-1")
        assert stop_resp.status_code == 200
        assert stop_resp.data["stopped"] is True
        assert stop_resp["Cache-Control"] == "no-store"

        res_req = factory.post("/agentcc/mcp/runs/run-1/resume/", {}, format="json")
        res_req.organization = org
        force_authenticate(res_req, user=admin)
        res_resp = MCPRunResumeView.as_view()(res_req, run_id="run-1")
        assert res_resp.status_code == 200
        assert res_resp.data["stopped"] is False

    actions = set(
        AuditLog.objects.filter(organization=org).values_list("action", flat=True)
    )
    assert {"mcp_run_stop", "mcp_run_resume"}.issubset(actions)


def test_run_guard_enforces_admin_role_and_cross_org_isolation():
    org_a, admin_a = _make_org_and_user("rg-iso-a", level=Level.ADMIN)
    org_b, _ = _make_org_and_user("rg-iso-b", level=Level.ADMIN)
    member_a = User.objects.create_user(
        email="rg-member-a@example.com",
        password="test-password-123",
        organization=org_a,
    )
    OrganizationMembership.objects.create(
        organization=org_a, user=member_a, level=Level.MEMBER
    )

    _seed_run(org_a, "evt-iso-a", run_id="run-a")
    _seed_run(org_b, "evt-iso-b", run_id="run-b")

    factory = APIRequestFactory()

    # Non-admin member refused 403
    mem_req = factory.get("/agentcc/mcp/runs/run-a/guard/")
    mem_req.organization = org_a
    force_authenticate(mem_req, user=member_a)
    assert MCPRunGuardView.as_view()(mem_req, run_id="run-a").status_code == 403

    # Cross-org run returns 404
    cross_req = factory.get("/agentcc/mcp/runs/run-b/guard/")
    cross_req.organization = org_a
    force_authenticate(cross_req, user=admin_a)
    assert MCPRunGuardView.as_view()(cross_req, run_id="run-b").status_code == 404


def test_run_guard_ambiguous_scope_invalid_body_and_error_mapping():
    org, admin = _make_org_and_user("rg-edge", level=Level.ADMIN)
    _seed_run(org, "evt-amb-1", run_id="run-amb", budget_scope="scope-1")
    _seed_run(org, "evt-amb-2", run_id="run-amb", budget_scope="scope-2")
    _seed_run(org, "evt-one", run_id="run-one")

    factory = APIRequestFactory()

    # Ambiguous budget scopes -> 409
    amb_req = factory.get("/agentcc/mcp/runs/run-amb/guard/")
    amb_req.organization = org
    force_authenticate(amb_req, user=admin)
    assert MCPRunGuardView.as_view()(amb_req, run_id="run-amb").status_code == 409

    # Duplicate JSON keys in stop body -> 400
    dup_req = factory.post(
        "/agentcc/mcp/runs/run-one/stop/",
        data='{"reason":"a","reason":"b"}',
        content_type="application/json",
    )
    dup_req.organization = org
    force_authenticate(dup_req, user=admin)
    assert MCPRunStopView.as_view()(dup_req, run_id="run-one").status_code == 400

    # Gateway unreachable -> 502
    bad_client = MagicMock()
    bad_client.get_run_guard.side_effect = RuntimeError("gateway down")
    with patch(
        "agentcc.views.mcp_run_guard.get_gateway_client", return_value=bad_client
    ):
        err_req = factory.get("/agentcc/mcp/runs/run-one/guard/")
        err_req.organization = org
        force_authenticate(err_req, user=admin)
        assert MCPRunGuardView.as_view()(err_req, run_id="run-one").status_code == 502

    # Audit DB failure on stop -> 503
    ok_client = MagicMock()
    ok_client.stop_run.return_value = _state(org, "run-one", stopped=True)
    with (
        patch("agentcc.views.mcp_run_guard.get_gateway_client", return_value=ok_client),
        patch.object(
            AuditLog.no_workspace_objects, "create", side_effect=DatabaseError("db err")
        ),
    ):
        db_req = factory.post("/agentcc/mcp/runs/run-one/stop/", {}, format="json")
        db_req.organization = org
        force_authenticate(db_req, user=admin)
        assert MCPRunStopView.as_view()(db_req, run_id="run-one").status_code == 503


def _log_model_call(org: Organization, request_id: str, **fields) -> None:
    values = {
        "started_at": datetime.now(UTC),
        "agent_run_id": "run-models",
        "budget_scope": None,
        **fields,
    }
    AgentccRequestLog.no_workspace_objects.create(
        organization=org, request_id=request_id, model="gpt-test", **values
    )


def _slow(*_args):
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_sleep(5)")
    return {"run-slow"}


def _call_guard(view, org, user, run_id, scope):
    client = MagicMock()
    client.get_run_guard.return_value = _state(org, scope)
    client.stop_run.side_effect = lambda _org, asked, **_: _state(
        org, asked, stopped=True
    )
    client.resume_run.return_value = _state(org, scope)
    factory = APIRequestFactory()
    path = f"/agentcc/mcp/runs/{run_id}/"
    request = (
        factory.get(path)
        if view is MCPRunGuardView
        else factory.post(path, {}, format="json")
    )
    request.organization = org
    force_authenticate(request, user=user)
    with patch("agentcc.views.mcp_run_guard.get_gateway_client", return_value=client):
        response = view.as_view()(request, run_id=run_id)
    return response, client


@pytest.mark.parametrize(
    "budget_scope, asked, scope",
    [
        (None, "run-models", "run-models"),
        ("", "run-models", "run-models"),
        ("budget-7", "run-models", "budget-7"),
        ("budget-7", "budget-7", "budget-7"),
    ],
)
def test_a_run_that_has_called_only_models_is_stopped_and_resumed(
    budget_scope, asked, scope
):
    org, admin = _make_org_and_user("rg-models")
    for index in range(2):
        _log_model_call(org, f"req-{index}", budget_scope=budget_scope)

    for view, command in (
        (MCPRunGuardView, "get_run_guard"),
        (MCPRunStopView, "stop_run"),
        (MCPRunResumeView, "resume_run"),
    ):
        response, client = _call_guard(view, org, admin, asked, scope)
        assert response.status_code == 200, response.data
        assert response.data["run_id"] == asked
        assert getattr(client, command).call_args.args == (str(org.pk), scope)
    assert set(
        AuditLog.objects.filter(organization=org).values_list("action", flat=True)
    ) == {"mcp_run_stop", "mcp_run_resume"}


def test_a_model_call_makes_a_run_only_for_its_organization_and_period():
    org, admin = _make_org_and_user("rg-models-a")
    other, _ = _make_org_and_user("rg-models-b")
    now = datetime.now(UTC)
    _log_model_call(other, "req-other", agent_run_id="run-other")
    _log_model_call(
        org, "req-old", agent_run_id="run-old", started_at=now - timedelta(days=8)
    )
    _log_model_call(org, "req-erased", agent_run_id="run-erased", deleted=True)
    for run_id, status in (
        ("run-other", 404),
        ("run-old", 404),
        ("run-erased", 404),
    ):
        for view in (MCPRunGuardView, MCPRunStopView, MCPRunResumeView):
            response, client = _call_guard(view, org, admin, run_id, run_id)
            assert response.status_code == status, run_id
            assert client.mock_calls == []


def test_a_stop_reaches_the_scopes_of_the_tool_calls_and_of_the_model_calls():
    org, admin = _make_org_and_user("rg-models-tools")
    _seed_run(org, "evt-mixed", run_id="run-models", budget_scope="")
    _log_model_call(org, "req-mixed", budget_scope="models-scope")
    for view in (MCPRunGuardView, MCPRunResumeView):
        response, client = _call_guard(view, org, admin, "run-models", "run-models")
        assert response.status_code == 409
        assert response.data["details"]["budget_scopes"] == [
            "models-scope",
            "run-models",
        ]
        assert client.mock_calls == []
    response, client = _call_guard(
        MCPRunStopView, org, admin, "run-models", "run-models"
    )
    assert response.status_code == 200, response.data
    assert response.data["stopped"] is True
    assert response.data["stopped_scopes"] == ["models-scope", "run-models"]
    assert response.data["scopes_left"] == []
    assert response.data["run_id"] == "run-models"
    assert [call.args for call in client.stop_run.call_args_list] == [
        (str(org.pk), "models-scope"),
        (str(org.pk), "run-models"),
    ]
    assert sorted(
        audit["run_scope"]
        for audit in AuditLog.objects.filter(
            organization=org, action="mcp_run_stop"
        ).values_list("metadata", flat=True)
    ) == ["models-scope", "run-models"]


@pytest.mark.parametrize(
    "failing, stopped, asked",
    [
        ({"b"}, ["a", "c", "d", "e"], 5),
        ({"a", "b"}, ["c", "d", "e"], 5),
        ({"a", "b", "c", "d"}, [], 3),
        ({"b", "c", "d"}, ["a"], 4),
    ],
)
def test_a_stop_names_the_scopes_that_it_could_not_reach(failing, stopped, asked):
    org, admin = _make_org_and_user("rg-left")
    for scope in ("a", "b", "c", "d", "e"):
        _log_model_call(org, f"req-{scope}", budget_scope=scope)
    client = MagicMock()

    def stop(_org, scope, **_):
        if scope in failing:
            raise GatewayClientError("no answer", status_code=502)
        return _state(org, scope, stopped=True)

    client.stop_run.side_effect = stop
    request = APIRequestFactory().post("/", {}, format="json")
    request.organization = org
    force_authenticate(request, user=admin)
    with patch("agentcc.views.mcp_run_guard.get_gateway_client", return_value=client):
        response = MCPRunStopView.as_view()(request, run_id="run-models")
    assert client.stop_run.call_count == asked
    assert (
        AuditLog.objects.filter(organization=org, action="mcp_run_stop").count()
    ) == len(stopped)
    if not stopped:
        assert (response.status_code, response.data["code"]) == (
            502,
            "gateway_unreachable",
        )
        return
    assert response.status_code == 200, response.data
    assert response.data["stopped"] is False
    assert response.data["stopped_scopes"] == stopped
    assert response.data["scopes_left"] == sorted({*"abcde"} - {*stopped})


@pytest.mark.parametrize(
    "error, status, code",
    [
        ("run_guard_unavailable", 503, "run_guard_unavailable"),
        ("internal_error", 502, "gateway_unreachable"),
    ],
)
def test_a_gateway_without_a_store_for_stops_says_so(error, status, code):
    org, admin = _make_org_and_user("rg-no-redis")
    _log_model_call(org, "req-no-redis")
    client = MagicMock()
    refusal = GatewayClientError("refused", status_code=503, error_code=error)
    client.get_run_guard.side_effect = client.stop_run.side_effect = refusal
    for view, method in ((MCPRunGuardView, "get"), (MCPRunStopView, "post")):
        request = getattr(APIRequestFactory(), method)("/", format="json")
        request.organization = org
        force_authenticate(request, user=admin)
        with patch(
            "agentcc.views.mcp_run_guard.get_gateway_client", return_value=client
        ):
            response = view.as_view()(request, run_id="run-models")
        assert (response.status_code, response.data["code"]) == (status, code)
    assert not AuditLog.objects.filter(organization=org).exists()


def test_each_budget_scope_of_a_run_is_stopped_by_itself(django_assert_num_queries):
    org, admin = _make_org_and_user("rg-scopes")
    for index, scope in enumerate((None, "one", "two")):
        _log_model_call(org, f"req-{index}", budget_scope=scope)
    _log_model_call(org, "req-3", agent_run_id="run-beside", budget_scope="two")

    for view in (MCPRunGuardView, MCPRunResumeView):
        response, client = _call_guard(view, org, admin, "run-models", "run-models")
        assert response.status_code == 409
        assert response.data["code"] == "run_scope_ambiguous"
        assert "tool call" not in response.data["result"]
        assert response.data["details"] == {
            "budget_scopes": ["one", "run-models", "two"]
        }
        assert client.mock_calls == []
    for scope in ("one", "run-models", "two"):
        response, client = _call_guard(MCPRunStopView, org, admin, f"~{scope}", scope)
        assert response.status_code == 200, response.data
        assert client.stop_run.call_args.args == (str(org.pk), scope)
    # The run has calls, but none with its ID for a budget scope.
    response, _ = _call_guard(MCPRunStopView, org, admin, "~run-beside", "run-beside")
    assert response.status_code == 404

    logs = AgentccRequestLog.no_workspace_objects.filter(organization=org)
    with django_assert_num_queries(1):
        assert _scopes_in(logs, "run-models") == {"one", "run-models", "two"}


@pytest.mark.parametrize(
    "mode, says", [("raw_050", "last seven days"), ("off", "does not store its")]
)
def test_an_unknown_run_is_told_what_is_stored(mode, says):
    org, admin = _make_org_and_user("rg-unknown")
    with patch(
        "agentcc.views.mcp_run_guard.resolve_org_log_storage_mode", return_value=mode
    ):
        response, client = _call_guard(MCPRunStopView, org, admin, "run-x", "run-x")
    assert (response.status_code, response.data["code"]) == (404, "not_found")
    assert says in response.data["result"]
    assert client.mock_calls == []


@pytest.mark.parametrize(
    "view, says",
    [
        (MCPRunGuardView, "The state of the run is not known"),
        (MCPRunStopView, "The run was not stopped"),
        (MCPRunResumeView, "The run was not resumed"),
    ],
)
def test_a_look_up_that_takes_too_long_says_that_nothing_happened(settings, view, says):
    settings.AGENTCC_READ_QUERY_TIMEOUT_SECONDS = 1
    org, admin = _make_org_and_user("rg-slow")
    for read in ("_tool_call_scopes", "_request_scopes"):
        with patch(f"agentcc.views.mcp_run_guard.{read}", side_effect=_slow):
            response, client = _call_guard(view, org, admin, "run-slow", "run-slow")
        assert (response.status_code, response.data["code"]) == (400, "query_timeout")
        assert (
            response.data["result"] == f"{says}: the look-up took too long. Try again."
        )
        assert client.mock_calls == []
    assert not AuditLog.objects.filter(organization=org).exists()


def test_a_run_with_a_tool_call_is_stopped_when_its_model_calls_are_slow_to_read(
    settings,
):
    settings.AGENTCC_READ_QUERY_TIMEOUT_SECONDS = 1
    org, admin = _make_org_and_user("rg-slow-models")
    _seed_run(org, "evt-slow", run_id="run-models", budget_scope="tools-scope")
    with patch("agentcc.views.mcp_run_guard._request_scopes", side_effect=_slow):
        response, client = _call_guard(
            MCPRunStopView, org, admin, "run-models", "tools-scope"
        )
    assert response.status_code == 200, response.data
    assert client.stop_run.call_args.args == (str(org.pk), "tools-scope")
