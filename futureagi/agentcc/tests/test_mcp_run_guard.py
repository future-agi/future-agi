"""DB, API, tenancy, audit, and error-boundary tests for MCP run guard."""

import threading
import time
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import httpx
import pytest
from django.db import DatabaseError, connection
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models import Organization, User
from accounts.models.audit_log import AuditLog
from accounts.models.organization_membership import OrganizationMembership
from agentcc.models import AgentccRequestLog, AgentccToolCall
from agentcc.services.gateway_client import GatewayClientError, get_gateway_client
from agentcc.views import mcp_run_guard as guard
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
            AuditLog.no_workspace_objects,
            "bulk_create",
            side_effect=DatabaseError("db err"),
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
    assert sorted(call.args for call in client.stop_run.call_args_list) == [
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
        ({"a", "b", "c", "d", "e"}, [], 3),
        ({"b", "c", "d"}, ["a"], 4),
    ],
)
def test_a_stop_names_the_scopes_that_it_could_not_reach(
    monkeypatch, failing, stopped, asked
):
    # One at a time and in this order, so that it is known which come before the third
    # that fails.
    monkeypatch.setattr(guard, "_STOPS_AT_ONCE", 1)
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


def _stop_scopes(org, user, client, scopes, view=MCPRunStopView):
    request = APIRequestFactory().post("/", {}, format="json")
    request.organization = org
    force_authenticate(request, user=user)
    with (
        patch.object(guard, "get_gateway_client", return_value=client),
        patch.object(guard, "_request_scopes", return_value=scopes),
    ):
        return view.as_view()(request, run_id="run-models")


def test_a_stop_reaches_thousands_of_scopes_in_time():
    org, admin = _make_org_and_user("rg-many")
    scopes = {f"scope-{index}" for index in range(3000)}
    asked, most, lock = [], [0, 0], threading.Lock()

    def stop(_org, scope, **_):
        with lock:
            asked.append(scope)
            most[0] += 1
            most[1] = max(most)
        time.sleep(0.004)
        with lock:
            most[0] -= 1
        return _state(org, scope, stopped=True)

    client = MagicMock()
    client.stop_run.side_effect = stop

    with CaptureQueriesContext(connection) as queries:
        answer = _stop_scopes(org, admin, client, scopes)
    assert answer.status_code == 200, answer.data
    assert len([q for q in queries if q["sql"].startswith("INSERT")]) <= 3
    data = answer.data
    assert (data["stopped"], data["scopes_left"]) == (True, [])
    assert data["stopped_scopes"] == sorted(scopes) == sorted(asked)
    assert 8 < most[1] <= 16
    logged = AuditLog.objects.filter(organization=org, action="mcp_run_stop")
    assert len({entry.target_id for entry in logged}) == logged.count() == 3000


def test_a_further_stop_goes_on_with_the_scopes_that_are_left(monkeypatch):
    org, admin = _make_org_and_user("rg-further")
    scopes = {f"scope-{index:03}" for index in range(300)}
    stopped, asked = set(), []

    def stop(_org, scope, **_):
        asked.append(scope)
        time.sleep(0.004)
        stopped.add(scope)
        return _state(org, scope, stopped=True)

    client = MagicMock()
    client.stop_run.side_effect = stop
    monkeypatch.setattr(guard, "_STOP_SECONDS", 0.03)
    turns = 0
    while stopped != scopes and turns < 100:
        turns += 1
        before = {*stopped}
        asked.clear()
        data = _stop_scopes(org, admin, client, scopes).data
        assert {*asked[:16]} & before == set() or len(before) > 284
        assert {*data["stopped_scopes"]} == stopped
        assert {*data["scopes_left"]} == scopes - stopped
        assert data["stopped"] is (stopped == scopes)
    assert 2 < turns < 100

    # A scope that was resumed, or whose stop is not confirmed, is asked for again first.
    client.resume_run.side_effect = lambda _org, scope: _state(org, scope)
    assert _stop_scopes(
        org, admin, client, {"scope-250"}, MCPRunResumeView
    ).status_code == (200)
    client.stop_run.side_effect = GatewayClientError("silence", may_have_acted=True)
    assert _stop_scopes(org, admin, client, {"scope-251"}).status_code == 502
    client.stop_run.side_effect = stop
    asked.clear()
    assert _stop_scopes(org, admin, client, scopes).data["stopped"] is True
    assert {*asked[:2]} == {"scope-250", "scope-251"}

    # One that was confirmed and now fails is left: it may have been resumed meanwhile.
    monkeypatch.setattr(guard, "_STOP_SECONDS", 15)
    client.stop_run.side_effect = lambda _org, scope, **_: (
        {} if scope == "scope-007" else _state(org, scope, stopped=True)
    )
    data = _stop_scopes(org, admin, client, scopes).data
    assert (data["stopped"], data["scopes_left"]) == (False, ["scope-007"])
    client.stop_run.side_effect = stop
    monkeypatch.setattr(guard, "_STOP_SECONDS", 0.03)

    # What was confirmed longer ago is not relied on.
    monkeypatch.setattr(guard, "_CONFIRMED_LATELY", timedelta(0))
    assert _stop_scopes(org, admin, client, scopes).data["stopped"] is False


@pytest.mark.parametrize(
    "view, command, says",
    [
        (MCPRunStopView, "stop_run", "may be stopped all the same"),
        (MCPRunResumeView, "resume_run", "may be resumed all the same"),
    ],
)
def test_a_change_without_an_answer_is_said_and_recorded(view, command, says):
    org, admin = _make_org_and_user("rg-silence")
    client = MagicMock()
    getattr(client, command).side_effect = GatewayClientError(
        "timed out", may_have_acted=True
    )
    response = _stop_scopes(org, admin, client, {"scope-1"}, view)
    assert (response.status_code, response.data["code"]) == (502, "gateway_unreachable")
    assert says in response.data["result"]
    (entry,) = AuditLog.objects.filter(organization=org)
    assert entry.actor == admin
    assert entry.metadata == {
        "run_id": "run-models",
        "run_scope": "scope-1",
        "outcome": "unknown",
    }
    # Beside scopes that did answer, it is left, and recorded as not known.
    if view is MCPRunStopView:
        client.stop_run.side_effect = lambda _org, scope, **_: (
            _state(org, scope, stopped=True) if scope == "scope-2" else {}
        )
        data = _stop_scopes(org, admin, client, {"scope-1", "scope-2"}).data
        assert (data["stopped_scopes"], data["scopes_left"]) == (
            ["scope-2"],
            ["scope-1"],
        )
        recorded = AuditLog.objects.filter(organization=org).values_list(
            "metadata__run_scope", "metadata__outcome"
        )
        assert sorted(recorded, key=str) == [
            ("scope-1", "unknown"),
            ("scope-1", "unknown"),
            ("scope-2", None),
        ]


@pytest.mark.parametrize(
    "failure, may_have_acted",
    [
        (httpx.ConnectError("x"), False),
        (httpx.ConnectTimeout("x"), False),
        (httpx.ReadTimeout("x"), True),
        (httpx.ReadError("x"), True),
        (httpx.RemoteProtocolError("x"), True),
        (None, False),
    ],
)
def test_the_client_says_whether_a_request_without_an_answer_was_sent(
    failure, may_have_acted
):
    def answer(_request):
        if failure is not None:
            raise failure
        return httpx.Response(503, json={"error": {"code": "run_guard_unavailable"}})

    real = httpx.Client
    with patch(
        "agentcc.services.gateway_client.httpx.Client",
        lambda **options: real(transport=httpx.MockTransport(answer), **options),
    ):
        with pytest.raises(GatewayClientError) as raised:
            get_gateway_client().stop_run("org", "run")
    assert raised.value.may_have_acted is may_have_acted


def test_a_gateway_that_does_not_answer_is_asked_a_few_times_only():
    org, admin = _make_org_and_user("rg-silent")
    client = MagicMock()

    def silent(*_args, **_kwargs):
        time.sleep(0.2)
        raise GatewayClientError("timed out")

    client.stop_run.side_effect = silent
    request = APIRequestFactory().post("/", {}, format="json")
    request.organization = org
    force_authenticate(request, user=admin)
    with (
        patch.object(guard, "get_gateway_client", return_value=client),
        patch.object(
            guard, "_request_scopes", return_value={f"s-{i}" for i in range(500)}
        ),
    ):
        response = MCPRunStopView.as_view()(request, run_id="run-models")
    assert (response.status_code, response.data["code"]) == (502, "gateway_unreachable")
    # Those of the first round, and what begins before the third of them has failed.
    assert client.stop_run.call_count <= 18


def test_the_stops_of_one_run_share_their_connections():
    org, admin = _make_org_and_user("rg-shared")
    opened, paths = [], []

    def answer(request):
        paths.append(request.url.path)
        scope = request.url.path.split("/")[-2]
        return httpx.Response(200, json=_state(org, scope, stopped=True))

    real = httpx.Client

    def open_client(**options):
        opened.append(options)
        return real(transport=httpx.MockTransport(answer), **options)

    request = APIRequestFactory().post("/", {}, format="json")
    request.organization = org
    force_authenticate(request, user=admin)
    with (
        patch("agentcc.services.gateway_client.httpx.Client", open_client),
        patch.object(
            guard, "_request_scopes", return_value={f"s-{i}" for i in range(60)}
        ),
    ):
        response = MCPRunStopView.as_view()(request, run_id="run-models")
    assert response.status_code == 200, response.data
    assert len(response.data["stopped_scopes"]) == len(paths) == 60
    assert len(opened) == 1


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
        assert "/agentcc/mcp/runs/~one/resume/" in response.data["result"]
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
