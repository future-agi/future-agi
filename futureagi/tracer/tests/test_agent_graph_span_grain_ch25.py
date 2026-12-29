"""Agent Graph in span grain, against the CH25 spans table.

On the Spans tab a trace is graphed when one of its in-window spans meets
every filter, the same rows the span list shows. The Traces tab keeps trace
grain: root-only metrics are read on the root, which must be in the window.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest

from tracer.services.clickhouse import exact_graph_reads
from tracer.services.clickhouse.v2.query_builders.span_list import (
    SpanListQueryBuilderV2,
)
from tracer.tests import test_graph_native_cost_coverage as graph_fixtures
from tracer.tests.test_graph_native_cost_coverage import (
    END,
    PROJECT,
    START,
    NativeAnalytics,
    insert_span,
)

native_graph_db = graph_fixtures.native_graph_db

WINDOW = {
    "column_id": "created_at",
    "filter_config": {
        "filter_type": "datetime",
        "filter_op": "between",
        "filter_value": [START, END],
    },
}


def _number_filter(column_id: str, value: float) -> dict[str, Any]:
    return {
        "column_id": column_id,
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "number",
            "filter_op": "greater_than",
            "filter_value": value,
        },
    }


COST = _number_filter("cost", 0.01)
TOKENS = _number_filter("total_tokens", 100)


def _name_not_agent(column_id: str = "span_name") -> dict[str, Any]:
    return {
        "column_id": column_id,
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "text",
            "filter_op": "not_equals",
            "filter_value": "agent",
        },
    }


def _left_out(lower: datetime, upper: datetime) -> dict[str, Any]:
    return {
        "column_id": "start_time",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "datetime",
            "filter_op": "not_between",
            "filter_value": [lower, upper],
        },
    }


def _at(minutes: int) -> datetime:
    return START + timedelta(minutes=minutes)


def _seed(client: Any, spans: list[tuple]) -> None:
    """``spans`` rows: (id, trace, parent, name, kind, minute, cost, tokens)."""
    for span_id, trace, parent, name, kind, minute, cost, tokens in spans:
        insert_span(
            client,
            span_id=span_id,
            trace=trace,
            parent=parent,
            name=name,
            kind=kind,
            start=_at(minute),
            cost=cost,
            tokens=tokens,
        )


def _graph(client: Any, filters: list[dict], observe_type: str) -> dict[str, Any]:
    return exact_graph_reads.read_exact_agent_graph(
        analytics=NativeAnalytics(client),
        project_id=PROJECT,
        filters=[WINDOW, *filters],
        observe_type=observe_type,
    )


def _node_ids(graph: dict[str, Any]) -> set[str]:
    return {node["id"] for node in graph["nodes"]}


TICKET_TRACE = [
    ("t-root", "t", "", "agent", "chain", 10, 0.0, 0),
    ("t-llm", "t", "t-root", "llm_call", "llm", 11, 0.02, 500),
]


@pytest.mark.integration
def test_span_grain_graphs_a_trace_whose_child_meets_the_cost_filter(
    native_graph_db,
):
    _seed(native_graph_db, TICKET_TRACE)

    span = _graph(native_graph_db, [COST], "span")
    trace = _graph(native_graph_db, [COST], "trace")

    assert span["query_complete"] is True
    assert _node_ids(span) == {"chain:agent", "llm:llm_call"}
    assert trace["nodes"] == []


@pytest.mark.integration
def test_span_grain_needs_one_span_meeting_every_filter(native_graph_db):
    _seed(
        native_graph_db,
        [
            ("t-root", "t", "", "agent", "chain", 10, 0.0, 0),
            ("t-a", "t", "t-root", "costly", "llm", 11, 0.02, 10),
            ("t-b", "t", "t-root", "wordy", "llm", 12, 0.0, 500),
        ],
    )

    assert _graph(native_graph_db, [COST, TOKENS], "span")["nodes"] == []

    _seed(native_graph_db, [("t-c", "t", "t-root", "both", "llm", 13, 0.02, 500)])

    assert _node_ids(_graph(native_graph_db, [COST, TOKENS], "span")) == {
        "chain:agent",
        "llm:costly",
        "llm:wordy",
        "llm:both",
    }


@pytest.mark.integration
def test_span_grain_negative_leaf_is_read_on_each_span(native_graph_db):
    _seed(native_graph_db, TICKET_TRACE)
    both = {"chain:agent", "llm:llm_call"}

    for column_id in ("span_name", "name"):
        graph = _graph(native_graph_db, [_name_not_agent(column_id)], "span")
        assert _node_ids(graph) == both
    # Trace grain reads the root-only trace name on the root, which is "agent".
    graph = _graph(native_graph_db, [_name_not_agent("name")], "trace")
    assert graph["nodes"] == []


ROOT_BEFORE_WINDOW = [
    ("t-root", "t", "", "agent", "chain", -180, 0.0, 0),
    ("t-llm", "t", "t-root", "llm_call", "llm", 11, 0.02, 500),
]


@pytest.mark.integration
def test_span_grain_admits_a_trace_whose_root_is_before_the_window(
    native_graph_db,
):
    _seed(native_graph_db, ROOT_BEFORE_WINDOW)

    assert _node_ids(_graph(native_graph_db, [COST], "span")) == {"llm:llm_call"}
    assert _graph(native_graph_db, [COST], "trace")["nodes"] == []


@pytest.mark.integration
def test_span_grain_left_out_dates_fence_the_witness(native_graph_db):
    _seed(
        native_graph_db,
        [
            *ROOT_BEFORE_WINDOW,
            ("t-tool", "t", "t-root", "tool_call", "tool", 30, 0.0, 0),
        ],
    )

    graph = _graph(native_graph_db, [COST, _left_out(_at(10), _at(12))], "span")

    assert graph["nodes"] == []


# (id, trace, parent, name, kind, minute, cost, tokens); every name is unique.
CONSISTENCY_SPANS = [
    ("t1-root", "T1", "", "agent-T1", "chain", 10, 0.0, 0),
    ("t1-llm", "T1", "t1-root", "llm-T1", "llm", 11, 0.02, 50),
    ("t2-root", "T2", "", "agent-T2", "chain", 20, 0.0, 0),
    ("t2-costly", "T2", "t2-root", "costly-T2", "llm", 21, 0.02, 10),
    ("t2-wordy", "T2", "t2-root", "wordy-T2", "llm", 22, 0.0, 500),
    ("t3-root", "T3", "", "agent-T3", "chain", 30, 0.0, 0),
    ("t3-both", "T3", "t3-root", "both-T3", "llm", 31, 0.02, 500),
    ("t4-root", "T4", "", "agent", "chain", 40, 0.0, 0),
    ("t5-root", "T5", "", "agent-T5", "chain", 50, 0.0, 0),
    ("t5-excluded", "T5", "t5-root", "excluded-T5", "llm", 51, 0.02, 500),
    ("t5-plain", "T5", "t5-root", "plain-T5", "tool", 53, 0.0, 0),
    ("t6-root", "T6", "", "early-T6", "chain", -180, 0.0, 0),
    ("t6-late", "T6", "t6-root", "late-T6", "llm", 60, 0.02, 500),
]
LEFT_OUT = (_at(51), _at(52))


@pytest.mark.integration
@pytest.mark.parametrize(
    ("filters", "left_out", "expected_traces"),
    [
        ([COST], False, {"T1", "T2", "T3", "T5", "T6"}),
        ([COST, TOKENS], False, {"T3", "T5", "T6"}),
        ([_name_not_agent()], False, {"T1", "T2", "T3", "T5", "T6"}),
        ([COST], True, {"T1", "T2", "T3", "T6"}),
    ],
    ids=["cost", "cost-and-tokens", "name-not-agent", "cost-left-out"],
)
def test_span_grain_graph_admits_exactly_the_traces_the_span_list_lists(
    native_graph_db, filters, left_out, expected_traces
):
    client = native_graph_db
    # The span list's projection reads it.
    client.execute("ALTER TABLE spans ADD COLUMN created_at DateTime64(6, 'UTC')")
    _seed(client, CONSISTENCY_SPANS)
    filters = [*filters, *([_left_out(*LEFT_OUT)] if left_out else [])]

    builder = SpanListQueryBuilderV2(
        project_id=PROJECT,
        filters=[WINDOW, *filters],
        page_size=len(CONSISTENCY_SPANS) + 1,
    )
    rows = NativeAnalytics(client).execute_ch_query(*builder.build()).data
    listed = {row["trace_id"] for row in rows}

    graph = _graph(client, filters, "span")
    trace_of = {name: trace for _, trace, _, name, *_ in CONSISTENCY_SPANS}
    admitted = {trace_of[node["name"]] for node in graph["nodes"]}

    assert listed == expected_traces
    assert admitted == listed

    def contributes(minute: int) -> bool:
        at = _at(minute)
        in_window = START <= at < END
        return in_window and not (left_out and LEFT_OUT[0] <= at < LEFT_OUT[1])

    assert {node["name"] for node in graph["nodes"]} == {
        name
        for _, trace, _, name, _, minute, *_ in CONSISTENCY_SPANS
        if trace in listed and contributes(minute)
    }
