"""A request that resolved no workspace queues no graph refresh.

The span, session and users graph views hand the dispatcher an organization
only together with a workspace; the dispatcher schedules a background refresh
only for a call that carries an organization. The session graph reads or
schedules a snapshot, including the cache-only probe before an inline latency
read, only for a call that carries both. The exact-aggregation worker refuses
an Observe job that names no workspace.
"""

from contextlib import contextmanager
from inspect import unwrap
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

PROJECT_ID = "11111111-1111-4111-8111-111111111111"
ORG_ID = "22222222-2222-4222-8222-222222222222"
WORKSPACE_ID = "33333333-3333-4333-8333-333333333333"


def _complete_graph(metric_name):
    return {
        "metric_name": metric_name,
        "data": [],
        "query_complete": True,
        "query_status": "complete",
        "query_sampled": False,
    }


def _install_action_wall(monkeypatch, module):
    @contextmanager
    def postgres_budget(_deadline):
        yield

    monkeypatch.setattr(module, "start_graph_action_deadline", lambda: object())
    monkeypatch.setattr(module, "graph_action_postgres_budget", postgres_budget)
    monkeypatch.setattr(module, "graph_action_remaining_ms", lambda _deadline: 4_000)
    monkeypatch.setattr(
        module,
        "finish_graph_action_response",
        lambda _deadline, response: response,
    )
    monkeypatch.setattr(
        module,
        "validate_property_graph_namespace",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(module, "V2AnalyticsQueryService", MagicMock)


def _workspace(has_workspace):
    return SimpleNamespace(id=WORKSPACE_ID) if has_workspace else None


def _call_span_graph(monkeypatch, *, has_workspace):
    from tracer.views import observation_span as span_view

    _install_action_wall(monkeypatch, span_view)
    dispatched = []

    def fetch(**kwargs):
        dispatched.append(kwargs)
        return _complete_graph("latency")

    monkeypatch.setattr(span_view, "fetch_system_metric_graph_ch", fetch)
    monkeypatch.setattr(span_view, "graph_execution_filters", lambda value: value)
    monkeypatch.setattr(span_view, "graph_query_evidence", lambda **_kwargs: {})
    monkeypatch.setattr(
        span_view,
        "bind_request_my_annotations_principal",
        lambda _request, value: value,
    )
    monkeypatch.setattr(
        span_view,
        "_project_workspace_scope_q",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        span_view,
        "_get_request_organization",
        lambda _request: SimpleNamespace(id=ORG_ID),
    )
    monkeypatch.setattr(
        span_view.Project,
        "objects",
        SimpleNamespace(
            get=lambda *_args, **_kwargs: SimpleNamespace(
                trace_type="observe", organization_id=ORG_ID
            )
        ),
    )
    request = SimpleNamespace(
        validated_query_data={"refresh": True},
        validated_data={
            "project_id": PROJECT_ID,
            "filters": [],
            "property": "average",
            "interval": "day",
            "req_data_config": {"id": "latency", "type": "SYSTEM_METRIC"},
        },
        workspace=_workspace(has_workspace),
    )
    view = span_view.ObservationSpanView()
    view.request = request
    response = unwrap(span_view.ObservationSpanView.get_graph_methods)(view, request)
    return response, dispatched


def _call_session_graph(monkeypatch, *, has_workspace):
    from tracer.views import trace_session as session_view

    _install_action_wall(monkeypatch, session_view)
    dispatched = []

    def fetch(**kwargs):
        dispatched.append(kwargs)
        return _complete_graph("session_count")

    monkeypatch.setattr(session_view, "fetch_session_graph_ch", fetch)
    monkeypatch.setattr(session_view, "graph_execution_filters", lambda value: value)
    monkeypatch.setattr(session_view, "graph_query_evidence", lambda **_kwargs: {})
    monkeypatch.setattr(
        session_view,
        "bind_request_my_annotations_principal",
        lambda _request, value: value,
    )
    project_scope = MagicMock()
    project_scope.get.return_value = SimpleNamespace(
        trace_type="observe", organization_id=ORG_ID
    )
    monkeypatch.setattr(
        session_view,
        "_project_queryset_for_request",
        lambda _request: project_scope,
    )
    request = SimpleNamespace(
        validated_query_data={"refresh": True},
        validated_data={
            "project_id": PROJECT_ID,
            "filters": [],
            "interval": "day",
            "req_data_config": {"id": "session_count", "type": "SYSTEM_METRIC"},
        },
        workspace=_workspace(has_workspace),
    )
    view = session_view.TraceSessionView()
    view.request = request
    response = unwrap(session_view.TraceSessionView.get_session_graph_data)(
        view, request
    )
    return response, dispatched


def _call_users_graph(monkeypatch, *, has_workspace, metric_type="SYSTEM_METRIC"):
    from tracer.views import project as project_view

    _install_action_wall(monkeypatch, project_view)
    dispatched = []

    def fetch(**kwargs):
        dispatched.append(kwargs)
        return _complete_graph("active_users")

    monkeypatch.setattr(project_view, "fetch_user_system_metric_graph_ch", fetch)
    monkeypatch.setattr(project_view, "fetch_eval_graph_ch", fetch)
    monkeypatch.setattr(project_view, "fetch_annotation_graph_ch", fetch)
    monkeypatch.setattr(
        project_view,
        "bind_request_my_annotations_principal",
        lambda _request, value: value,
    )
    eval_scope = MagicMock()
    eval_scope.exists.return_value = True
    monkeypatch.setattr(
        project_view.CustomEvalConfig.objects,
        "filter",
        lambda **_kwargs: eval_scope,
    )
    view = project_view.ProjectView()
    monkeypatch.setattr(
        view,
        "_get_project_in_scope",
        lambda _project_id: SimpleNamespace(organization_id=ORG_ID),
    )
    request = SimpleNamespace(
        validated_query_data={"refresh": True},
        validated_data={
            "project_id": PROJECT_ID,
            "filters": [],
            "interval": "day",
            "req_data_config": {
                "id": "active_users" if metric_type == "SYSTEM_METRIC" else "metric-id",
                "type": metric_type,
            },
        },
        workspace=_workspace(has_workspace),
    )
    view.request = request
    response = unwrap(project_view.ProjectView.get_users_aggregate_graph_data)(
        view, request
    )
    return response, dispatched


@pytest.mark.unit
def test_span_graph_without_workspace_passes_no_organization(monkeypatch):
    response, dispatched = _call_span_graph(monkeypatch, has_workspace=False)

    assert response.status_code == 200
    assert len(dispatched) == 1
    assert dispatched[0]["organization_id"] is None
    assert dispatched[0]["workspace_id"] is None


@pytest.mark.unit
def test_span_graph_with_workspace_passes_organization(monkeypatch):
    response, dispatched = _call_span_graph(monkeypatch, has_workspace=True)

    assert response.status_code == 200
    assert dispatched[0]["organization_id"] == ORG_ID
    assert dispatched[0]["workspace_id"] == WORKSPACE_ID


@pytest.mark.unit
def test_session_graph_without_workspace_passes_no_organization(monkeypatch):
    response, dispatched = _call_session_graph(monkeypatch, has_workspace=False)

    assert response.status_code == 200
    assert len(dispatched) == 1
    assert dispatched[0]["organization_id"] is None
    assert dispatched[0]["workspace_id"] is None


@pytest.mark.unit
def test_session_graph_with_workspace_passes_organization(monkeypatch):
    response, dispatched = _call_session_graph(monkeypatch, has_workspace=True)

    assert response.status_code == 200
    assert dispatched[0]["organization_id"] == ORG_ID
    assert dispatched[0]["workspace_id"] == WORKSPACE_ID


@pytest.mark.unit
@pytest.mark.parametrize("metric_type", ["SYSTEM_METRIC", "EVAL", "ANNOTATION"])
def test_users_graph_without_workspace_passes_no_organization(monkeypatch, metric_type):
    response, dispatched = _call_users_graph(
        monkeypatch, has_workspace=False, metric_type=metric_type
    )

    assert response.status_code == 200
    assert len(dispatched) == 1
    assert dispatched[0]["organization_id"] is None
    assert dispatched[0]["workspace_id"] is None


@pytest.mark.unit
@pytest.mark.parametrize("metric_type", ["SYSTEM_METRIC", "EVAL", "ANNOTATION"])
def test_users_graph_with_workspace_passes_organization(monkeypatch, metric_type):
    response, dispatched = _call_users_graph(
        monkeypatch, has_workspace=True, metric_type=metric_type
    )

    assert response.status_code == 200
    assert dispatched[0]["organization_id"] == ORG_ID
    assert dispatched[0]["workspace_id"] == WORKSPACE_ID


@pytest.mark.unit
def test_dispatcher_without_organization_schedules_no_refresh(monkeypatch):
    from tracer.services.clickhouse import graph_dispatch

    def refuse_schedule(**_kwargs):
        raise AssertionError("a refresh was scheduled without an organization")

    monkeypatch.setattr(graph_dispatch, "_read_or_refresh_exact_graph", refuse_schedule)
    monkeypatch.setattr(
        graph_dispatch,
        "_affordable_user_graph_read",
        lambda **_kwargs: None,
    )
    monkeypatch.setattr(
        graph_dispatch,
        "read_exact_user_system_graph",
        lambda **_kwargs: _complete_graph("active_users"),
    )

    result = graph_dispatch.fetch_user_system_metric_graph_ch(
        analytics=MagicMock(),
        project_id=PROJECT_ID,
        filters=[],
        interval="day",
        metric_id="active_users",
        refresh=True,
        organization_id=None,
        workspace_id=None,
    )

    assert result["query_status"] == "complete"


def _fetch_session_system_graph(
    monkeypatch, *, refresh, organization_id, workspace_id, metric_id="cost"
):
    from tracer.services.clickhouse import session_graph

    snapshot_calls = []

    def spy(namespace, identity, **kwargs):
        # Every snapshot cache call: a cache-only probe or a scheduled refresh.
        snapshot_calls.append({"identity": identity, **kwargs})
        return _complete_graph(metric_id)

    monkeypatch.setattr(session_graph, "read_or_schedule_exact_snapshot", spy)
    result = session_graph.fetch_session_graph_ch(
        analytics=MagicMock(),
        project_id=PROJECT_ID,
        filters=[],
        interval="day",
        req_data_config={"id": metric_id, "type": "SYSTEM_METRIC"},
        refresh=refresh,
        organization_id=organization_id,
        workspace_id=workspace_id,
    )
    return result, snapshot_calls


def _assert_read_cost_gate_envelope(result, metric_id):
    assert result["metric_name"] == metric_id
    assert result["query_status"] == "degraded"
    assert result["query_error_code"] == "read_budget_exceeded"
    assert result["query_provenance"] == "read_cost_gate"
    assert result["data"] == []


# A request with an organization but no workspace is answered like one with
# neither: the session graph reads and schedules no snapshot for either.
_WITHOUT_WORKSPACE = [
    pytest.param(None, id="no-organization"),
    pytest.param(ORG_ID, id="organization-only"),
]


@pytest.mark.unit
@pytest.mark.parametrize("refresh", [False, True])
@pytest.mark.parametrize("metric_id", ["cost", "tokens"])
@pytest.mark.parametrize("organization_id", _WITHOUT_WORKSPACE)
def test_session_system_graph_without_workspace_schedules_nothing(
    monkeypatch, organization_id, metric_id, refresh
):
    result, snapshot_calls = _fetch_session_system_graph(
        monkeypatch,
        refresh=refresh,
        organization_id=organization_id,
        workspace_id=None,
        metric_id=metric_id,
    )

    assert snapshot_calls == []
    _assert_read_cost_gate_envelope(result, metric_id)


@pytest.mark.unit
@pytest.mark.parametrize("refresh", [False, True])
@pytest.mark.parametrize("metric_id", ["cost", "tokens"])
def test_session_system_graph_with_workspace_still_schedules(
    monkeypatch, metric_id, refresh
):
    result, snapshot_calls = _fetch_session_system_graph(
        monkeypatch,
        refresh=refresh,
        organization_id=ORG_ID,
        workspace_id=WORKSPACE_ID,
        metric_id=metric_id,
    )

    assert result["query_status"] == "complete"
    assert len(snapshot_calls) == 1
    assert snapshot_calls[0]["refresh"] is refresh
    assert snapshot_calls[0]["identity"]["organization_id"] == ORG_ID
    assert snapshot_calls[0]["identity"]["workspace_id"] == WORKSPACE_ID


def _affordable_inline_latency(monkeypatch, inline_result):
    """A latency scope that may run inline; the inline read answers
    ``inline_result``. Returns the recorded inline calls."""

    from tracer.services.clickhouse import session_graph

    inline_calls = []

    def inline(**kwargs):
        inline_calls.append(kwargs)
        return inline_result

    monkeypatch.setattr(
        session_graph, "session_latency_may_inline", lambda **_kwargs: True
    )
    monkeypatch.setattr(session_graph, "_inline_session_latency_graph", inline)
    return inline_calls


@pytest.mark.unit
@pytest.mark.parametrize("refresh", [False, True])
@pytest.mark.parametrize("organization_id", _WITHOUT_WORKSPACE)
def test_session_latency_without_workspace_never_reads_the_snapshot_cache(
    monkeypatch, organization_id, refresh
):
    inline_calls = _affordable_inline_latency(monkeypatch, None)

    result, snapshot_calls = _fetch_session_system_graph(
        monkeypatch,
        refresh=refresh,
        organization_id=organization_id,
        workspace_id=None,
        metric_id="latency",
    )

    # Neither the cache-only probe before the inline read nor a refresh after.
    assert snapshot_calls == []
    assert len(inline_calls) == 1
    _assert_read_cost_gate_envelope(result, "latency")


@pytest.mark.unit
@pytest.mark.parametrize("refresh", [False, True])
@pytest.mark.parametrize("organization_id", _WITHOUT_WORKSPACE)
def test_session_latency_without_workspace_is_answered_inline(
    monkeypatch, organization_id, refresh
):
    inline_calls = _affordable_inline_latency(monkeypatch, _complete_graph("latency"))

    result, snapshot_calls = _fetch_session_system_graph(
        monkeypatch,
        refresh=refresh,
        organization_id=organization_id,
        workspace_id=None,
        metric_id="latency",
    )

    assert snapshot_calls == []
    assert len(inline_calls) == 1
    assert result["query_status"] == "complete"
    assert result["metric_name"] == "latency"


@pytest.mark.unit
@pytest.mark.parametrize(
    "namespace",
    [
        "observe-system-graph",
        "observe-user-system-graph",
        "observe-session-system-graph",
        "observe-eval-graph",
        "observe-annotation-graph",
    ],
)
def test_worker_refuses_observe_job_without_workspace(monkeypatch, namespace):
    from tracer.tasks import exact_aggregation

    def refuse_analytics():
        raise AssertionError("an aggregation ran for a job without a workspace")

    monkeypatch.setattr(exact_aggregation, "_exact_observe_analytics", refuse_analytics)
    identity = {
        "organization_id": ORG_ID,
        "project_id": PROJECT_ID,
        "filters": [],
        "interval": "day",
        "metric_id": "active_users",
    }

    with pytest.raises(ValueError, match="needs a workspace"):
        exact_aggregation._load_exact_payload(namespace, identity)


@pytest.mark.unit
def test_worker_scope_check_refuses_empty_workspace_before_any_lookup():
    from tracer.tasks import exact_aggregation

    for workspace_id in (None, ""):
        with pytest.raises(ValueError, match="needs a workspace"):
            exact_aggregation._reauthorize_exact_observe_project(
                {
                    "organization_id": ORG_ID,
                    "project_id": PROJECT_ID,
                    "workspace_id": workspace_id,
                }
            )
