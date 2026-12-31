"""The Agent Graph endpoint, what it draws of stored spans, and its payload."""

from datetime import UTC, datetime, timedelta
from inspect import unwrap
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from tracer.services.trajectdb.graph_dispatch import fetch_agent_graph_ch
from tracer.services.trajectdb.query_builders.agent_graph import (
    AgentGraphQueryBuilderV2,
)
from tracer.tests._tdb_seed import seed_spans

PROJECT_ID = "11111111-1111-4111-8111-111111111111"
WORKSPACE_ID = "33333333-3333-4333-8333-333333333333"
WORKSPACE = SimpleNamespace(id=WORKSPACE_ID)
START = datetime(2026, 8, 1, tzinfo=UTC)
FINAL_STATUS_FILTER = {
    "column_id": "final_status",
    "display_name": "final_status",
    "filter_config": {
        "filter_type": "text",
        "filter_op": "in",
        "filter_value": ["Rechazado"],
        "col_type": "SPAN_ATTRIBUTE",
    },
}


def _complete_payload():
    return {
        "nodes": [],
        "edges": [],
        "path_edges": [],
        "query_complete": True,
        "query_status": "complete",
        "query_sampled": False,
    }


def _call_agent_graph(
    monkeypatch,
    *,
    side_effect=None,
    refresh=False,
    workspace=WORKSPACE,
    observe_type="trace",
):
    from tracer.views import trace as trace_view

    project_scope = MagicMock()
    project_scope.filter.return_value.first.return_value = object()
    fetch = MagicMock(return_value=_complete_payload())
    if side_effect is not None:
        fetch.side_effect = side_effect
    monkeypatch.setattr(
        trace_view, "_project_queryset_for_request", lambda _request: project_scope
    )
    monkeypatch.setattr(trace_view, "fetch_agent_graph_ch", fetch)
    monkeypatch.setattr(
        trace_view,
        "bind_request_my_annotations_principal",
        lambda _request, filters: filters,
    )

    request = SimpleNamespace(
        validated_query_data={
            "project_id": PROJECT_ID,
            "filters": [FINAL_STATUS_FILTER],
            "refresh": refresh,
            "observe_type": observe_type,
        },
        workspace=workspace,
    )
    view = trace_view.TraceView()
    view.request = request
    response = unwrap(trace_view.TraceView.agent_graph)(view, request)
    return response, fetch


@pytest.mark.unit
def test_agent_graph_http_path_schedules_exact_snapshot_without_sync_ch(monkeypatch):
    response, fetch = _call_agent_graph(monkeypatch, refresh=True)

    assert response.status_code == 200
    assert response.data["result"] == _complete_payload()
    fetch.assert_called_once_with(
        project_id=PROJECT_ID,
        filters=[FINAL_STATUS_FILTER],
        refresh=True,
        observe_type="trace",
        workspace_id=WORKSPACE_ID,
    )


@pytest.mark.unit
def test_agent_graph_http_path_forwards_the_span_grain(monkeypatch):
    response, fetch = _call_agent_graph(monkeypatch, observe_type="span")

    assert response.status_code == 200
    fetch.assert_called_once_with(
        project_id=PROJECT_ID,
        filters=[FINAL_STATUS_FILTER],
        refresh=False,
        observe_type="span",
        workspace_id=WORKSPACE_ID,
    )


@pytest.mark.unit
@pytest.mark.parametrize("refresh", [False, True])
def test_agent_graph_without_a_workspace_schedules_no_snapshot(monkeypatch, refresh):
    """Agent Graph snapshots are kept per workspace. A request with no
    workspace is answered at once and no snapshot is looked up or scheduled."""
    response, fetch = _call_agent_graph(monkeypatch, refresh=refresh, workspace=None)

    assert response.status_code == 400
    fetch.assert_not_called()


# -- which traces it draws, on stored spans ------------------------------------


def _item(column, op, value, kind="text", col_type="SYSTEM_METRIC"):
    return {
        "column_id": column,
        "filter_config": {
            "col_type": col_type,
            "filter_type": kind,
            "filter_op": op,
            "filter_value": value,
        },
    }


HOUR = _item(
    "created_at",
    "between",
    [START.isoformat(), (START + timedelta(hours=1)).isoformat()],
    "datetime",
)
IS_REMOTE = _item("span_name", "equals", "remote-child")
IS_DEAR = _item("cost", "greater_than", 0.01, "number")
NO_EVAL = _item("has_eval", "equals", False, "boolean")


@pytest.fixture
def stored(observe_project):
    """``near``: its root and a remote child in the hour, the child dear.
    ``other``: a root and a cheap child. ``early``: the same two spans as
    ``near``, but its root starts before the hour."""
    pid = str(observe_project.id)

    def span(trace, name, at, *, parent=None, cost=0.0):
        return {
            "project_id": pid,
            "trace_id": f"{pid}-{trace}",
            "id": f"{pid}-{trace}-{name}",
            "parent_span_id": parent and f"{pid}-{trace}-{parent}",
            "observation_type": "agent" if parent is None else "tool",
            "name": f"{trace}-root" if parent is None else name,
            "status": "OK",
            "cost": cost,
            "start_time": at,
            "end_time": at + timedelta(seconds=1),
        }

    minute = timedelta(minutes=1)
    seed_spans(
        [
            span("near", "root", START + minute),
            span("near", "remote-child", START + 2 * minute, parent="root", cost=0.5),
            span("other", "root", START + minute),
            span("other", "local-child", START + 2 * minute, parent="root"),
            span("early", "root", START - minute),
            span("early", "remote-child", START + minute, parent="root", cost=0.5),
        ]
    )
    return pid


def _drawn(pid, *filters, observe_type="trace"):
    payload = fetch_agent_graph_ch(
        project_id=pid, filters=[HOUR, *filters], observe_type=observe_type
    )
    assert payload["query_complete"] is True
    nodes = {node["name"]: node["trace_count"] for node in payload["nodes"]}
    return nodes, {(edge["source"], edge["target"]) for edge in payload["edges"]}


NEAR = (
    {"near-root": 1, "remote-child": 1},
    {("agent:near-root", "tool:remote-child")},
)
BOTH = (
    {"near-root": 1, "remote-child": 1, "other-root": 1, "local-child": 1},
    {
        ("agent:near-root", "tool:remote-child"),
        ("agent:other-root", "tool:local-child"),
    },
)


@pytest.mark.django_db
def test_a_trace_is_drawn_whole_when_its_root_is_in_the_window(stored):
    assert _drawn(stored) == BOTH
    # Any span of a trace meets the filter; the whole trace is drawn.
    assert _drawn(stored, IS_REMOTE) == NEAR


@pytest.mark.django_db
def test_the_span_grain_draws_the_traces_of_one_matching_span(stored):
    nodes, _ = _drawn(stored, IS_REMOTE, IS_DEAR, observe_type="span")
    # The trace whose root began earlier has a span in the window.
    assert nodes == {"near-root": 1, "remote-child": 2}
    # No one span is both.
    is_root = _item("span_name", "equals", "near-root")
    assert _drawn(stored, is_root, IS_DEAR, observe_type="span") == ({}, set())


@pytest.mark.django_db
@pytest.mark.parametrize("observe_type", ["trace", "span"])
def test_a_filter_for_no_eval_keeps_what_has_none(stored, observe_type):
    nodes, _ = _drawn(stored, NO_EVAL, observe_type=observe_type)
    assert nodes == BOTH[0] | ({"remote-child": 2} if observe_type == "span" else {})
    has_eval = _item("has_eval", "equals", True, "boolean")
    assert _drawn(stored, has_eval, observe_type=observe_type) == ({}, set())


# -- the payload ----------------------------------------------------------------


def _row(kind, source, target="", count=1, **extra):
    return {
        "row_kind": kind,
        "source_id": source,
        "target_id": target,
        "exact": 1,
        "item_count": count,
        "avg_latency_ms": 5,
        "total_tokens": 0,
        "total_cost": 0,
        "error_count": 0,
        "known_cost_fact_count": 0,
        "unknown_cost_fact_count": 0,
        "trace_count": count,
        "member_count": 1,
        **extra,
    }


def _format(rows):
    return AgentGraphQueryBuilderV2(project_id=PROJECT_ID, filters=[]).format_result(
        rows
    )


@pytest.mark.unit
def test_agent_graph_formatter_never_relabels_parent_edges_as_path_edges():
    node = _row(
        "node",
        "agent:agent",
        count=4,
        avg_latency_ms=12.5,
        total_tokens=8,
        total_cost=0.25,
        error_count=1,
        known_cost_fact_count=4,
        trace_count=3,
    )
    payload = _format([node, _row("edge", "agent:agent", "tool:lookup", 2)])

    [drawn] = payload["nodes"]
    coverage = drawn.pop("cost_coverage")
    assert coverage == {**coverage, "known_fact_count": 4, "unknown_fact_count": 0}
    assert drawn == {
        "id": "agent:agent",
        "name": "agent",
        "type": "agent",
        "span_count": 4,
        "avg_latency_ms": 12.5,
        "total_tokens": 8,
        "total_cost": 0.25,
        "error_count": 1,
        "trace_count": 3,
    }
    [edge] = payload["edges"]
    assert (edge["source"], edge["target"]) == ("agent:agent", "tool:lookup")
    assert payload["path_edges"] == []
    assert payload["graph_collapsed"] is False


@pytest.mark.unit
@pytest.mark.parametrize(
    "recorded_parent_edges",
    [
        pytest.param(
            [
                ("chain:rag-pipeline", "chain:query-enhancement"),
                ("chain:rag-pipeline", "retriever:retrieval"),
                ("chain:rag-pipeline", "reranker:reranking"),
                ("chain:rag-pipeline", "chain:generation"),
                ("chain:generation", "llm:GenerateContent"),
                ("chain:rag-pipeline", "evaluator:evaluations"),
            ],
            id="rag-pipeline",
        ),
        pytest.param(
            [
                ("agent:invoke_agent weather-agent", "llm:chat gemini-2.5-flash"),
                ("llm:chat gemini-2.5-flash", "unknown:model_step weather-agent"),
                (
                    "unknown:model_step weather-agent",
                    "unknown:model_inference weather-agent",
                ),
                (
                    "unknown:model_step weather-agent",
                    "tool:execute_tool weatherTool",
                ),
            ],
            id="weather-agent",
        ),
    ],
)
def test_agent_graph_real_shapes_never_invent_sibling_chains(recorded_parent_edges):
    payload = _format([_row("edge", *pair, 40) for pair in recorded_parent_edges])

    expected = set(recorded_parent_edges)
    assert {(edge["source"], edge["target"]) for edge in payload["edges"]} == expected
    assert payload["path_edges"] == []


@pytest.mark.unit
def test_agent_graph_formatter_labels_blank_span_name():
    from tracer.serializers.trace import TraceAgentGraphResultSerializer

    payload = _format(
        [
            _row("node", "agent:root", count=2),
            _row("node", "llm:"),
            _row("edge", "agent:root", "llm:"),
        ]
    )
    unnamed_node = next(node for node in payload["nodes"] if node["id"] == "llm:")
    assert unnamed_node["name"] == "(unnamed)"
    assert unnamed_node["type"] == "llm"
    assert payload["edges"][0]["source"] == "agent:root"
    assert payload["edges"][0]["target"] == "llm:"

    serializer = TraceAgentGraphResultSerializer(data=payload)
    assert serializer.is_valid(), serializer.errors
