"""The cost of a session: one number, in its list row and on its page.

Floats summed in another order can give another last digit. Which order the
store keeps the spans in must not show, and a cost nobody knows is not a zero.
"""

from __future__ import annotations

import itertools
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from tracer.models.trace_session import TraceSession
from tracer.services.trajectdb.query_builders.trace_list import TraceListQueryBuilder
from tracer.tests._tdb_seed import seed_spans, seed_trace_sessions

LIST = "/tracer/trace-session/list_sessions/"
START = datetime(2026, 12, 1, 12, tzinfo=UTC)
# Their sum differs in its last digit with the order.
COSTS = (0.1, 0.2, 0.3, 0.7, 1e-7)


def _filter(
    column: str, value: Any, *, kind: str = "number", operation: str = "greater_than"
) -> dict[str, Any]:
    return {
        "column_id": column,
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": kind,
            "filter_op": operation,
            "filter_value": value,
        },
    }


def _time_filter() -> dict[str, Any]:
    return _filter(
        "created_at",
        [
            (START - timedelta(hours=1)).isoformat(),
            (START + timedelta(hours=1)).isoformat(),
        ],
        kind="datetime",
        operation="between",
    )


def _seed(project, costs, *, unknown=False, one_trace=True) -> str:
    """A session whose spans cost ``costs``, stored one after another."""
    stored = TraceSession.objects.create(project=project, name=str(uuid.uuid4()))
    seed_trace_sessions([stored])
    session, trace = str(stored.id), str(uuid.uuid4())
    for number, cost in enumerate(costs):
        seed_spans(
            [
                {
                    "project_id": str(project.id),
                    "trace_id": trace if one_trace else str(uuid.uuid4()),
                    "id": f"{session}-{number}",
                    "trace_session_id": session,
                    "name": "call",
                    "observation_type": "llm",
                    "status": "OK",
                    "start_time": START + timedelta(seconds=number),
                    "end_time": START + timedelta(seconds=number + 1),
                    "cost": cost,
                    "prompt_tokens": 1,
                    "total_tokens": 1,
                }
            ]
        )
    if unknown:
        seed_spans(
            [
                {
                    "project_id": str(project.id),
                    "trace_id": trace,
                    "id": f"{session}-unknown",
                    "trace_session_id": session,
                    "name": "call",
                    "observation_type": "llm",
                    "status": "OK",
                    "start_time": START,
                    "end_time": START,
                    "prompt_tokens": 1,
                    "total_tokens": 1,
                    "span_attributes": {"fi.cost.kind": "unknown"},
                }
            ]
        )
    return session


def _listed(client, project, *filters) -> dict[str, Any]:
    response = client.post(
        LIST,
        {
            "project_id": str(project.id),
            "filters": [_time_filter(), *filters],
            "page_number": 0,
            "page_size": 50,
        },
        format="json",
    )
    assert response.status_code == 200, response.content
    table = response.json()["result"]["table"]
    return {row["session_id"]: row["total_cost"] for row in table}


@pytest.mark.django_db
@pytest.mark.parametrize("one_trace", [True, False], ids=["one-trace", "many-traces"])
def test_the_order_of_the_spans_does_not_show(auth_client, observe_project, one_trace):
    orders = list(itertools.permutations(COSTS))[::17]
    sessions = [_seed(observe_project, order, one_trace=one_trace) for order in orders]

    costs = _listed(auth_client, observe_project)
    assert set(costs) == set(sessions)
    assert set(costs.values()) == {costs[sessions[0]]}
    assert costs[sessions[0]] == pytest.approx(sum(COSTS), abs=1e-12)


@pytest.mark.django_db
def test_the_list_and_the_page_show_the_same_cost(auth_client, observe_project):
    priced = _seed(observe_project, COSTS)
    free = _seed(observe_project, [0.0])
    unpriced = _seed(observe_project, [0.5], unknown=True)

    costs = _listed(auth_client, observe_project)
    assert costs[priced] == pytest.approx(sum(COSTS), abs=1e-6)
    assert costs[free] == 0
    assert costs[unpriced] is None
    for session, cost in costs.items():
        page = auth_client.get(f"/tracer/trace-session/{session}/")
        assert page.status_code == 200, page.content
        metadata = page.json()["result"]["session_metadata"]
        assert metadata["total_cost"] == cost
        assert metadata["total_traces"] == 1


@pytest.mark.django_db
@pytest.mark.parametrize("column", ["total_cost", "total_tokens"])
def test_a_usage_filter_compares_the_whole_session(auth_client, observe_project, column):
    # No span alone is above the limit.
    large = _seed(observe_project, [0.6, 0.6, 0.6])
    _seed(observe_project, [0.6])

    limit = {"total_cost": 1.5, "total_tokens": 2}[column]
    assert set(_listed(auth_client, observe_project, _filter(column, limit))) == {large}


@pytest.mark.unit
def test_trace_typed_cost_filter_reads_the_root_span_cost() -> None:
    # Trace-typed eval tasks and trace bulk selection filter on the root
    # span's own cost column, not on a total of the trace.
    def id_query(filters: list[dict[str, Any]]) -> str:
        sql, _ = TraceListQueryBuilder(
            project_id=str(uuid.uuid4()), filters=filters
        ).build_id_query()
        return sql

    unfiltered = id_query([_time_filter()])
    filtered = id_query(
        [_time_filter(), _filter("cost", 0.6, operation="greater_than_or_equal")]
    )
    assert filtered != unfiltered
    for sql in (filtered, unfiltered):
        assert "sum(" not in sql
