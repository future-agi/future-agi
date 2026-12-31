"""Session list/count/graph filter-contract parity tests."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from tracer.serializers.trace_session import (
    TraceSessionGraphDataRequestSerializer,
    TraceSessionListQuerySerializer,
    TraceSessionRetrieveQuerySerializer,
)
from tracer.services.trajectdb.client import TrajectDbClient
from tracer.tests._tdb_seed import seed_spans

PROJECT_ID = "11111111-1111-4111-8111-111111111111"
START = datetime(2026, 1, 1, tzinfo=UTC)
END = datetime(2026, 1, 4, tzinfo=UTC)


def _time_filter(
    operator: str = "between",
    value: object | None = None,
) -> dict:
    if value is None and operator == "between":
        value = [START.isoformat(), END.isoformat()]
    return {
        "column_id": "created_at",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "datetime",
            "filter_op": operator,
            "filter_value": value,
        },
    }


def _numeric_filter(operator: str, value: object | None) -> dict:
    return {
        "column_id": "traces_count",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "number",
            "filter_op": operator,
            "filter_value": value,
        },
    }


def _list_and_graph(client, project, filters: list[dict]):
    """The sessions listed, their total, and the total of the graph."""
    listed = client.post(
        "/tracer/trace-session/list_sessions/",
        {
            "project_id": str(project.id),
            "filters": filters,
            "page_number": 0,
            "page_size": 50,
        },
        format="json",
    )
    assert listed.status_code == 200, listed.content
    drawn = client.post(
        "/tracer/trace-session/get_session_graph_data/",
        {
            "project_id": str(project.id),
            "filters": filters,
            "interval": "day",
            "property": "average",
            "req_data_config": {"id": "session_count", "type": "SYSTEM_METRIC"},
        },
        format="json",
    )
    assert drawn.status_code == 200, drawn.content
    result, graph = listed.json()["result"], drawn.json()["result"]
    assert graph["query_complete"] is True
    return (
        {row["session_id"] for row in result["table"]},
        result["metadata"]["total_rows"],
        sum(point["value"] or 0 for point in graph["data"]),
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "operator, kept", [("in", {2, 3}), ("not_in", {1, 4}), ("equals", {3})]
)
def test_the_session_list_its_count_and_the_graph_agree(
    auth_client, observe_project, operator, kept
):
    sessions = {traces: str(uuid.uuid4()) for traces in (1, 2, 3, 4)}
    seed_spans(
        {
            "project_id": str(observe_project.id),
            "trace_id": f"{session}-{number}",
            "id": f"{session}-{number}",
            "trace_session_id": session,
            "name": "root",
            "observation_type": "chain",
            "status": "OK",
            "start_time": START + timedelta(days=1, hours=traces),
            "end_time": START + timedelta(days=1, hours=traces, seconds=1),
        }
        for traces, session in sessions.items()
        for number in range(traces)
    )
    value = 3 if operator == "equals" else [2, 3]
    listed, total, drawn = _list_and_graph(
        auth_client,
        observe_project,
        [_time_filter(), _numeric_filter(operator, value)],
    )
    assert listed == {sessions[traces] for traces in kept}
    assert total == drawn == len(kept)


@pytest.mark.unit
@pytest.mark.parametrize(
    "filter_item",
    [
        {
            "column_id": "cost",
            "filter_config": {
                "col_type": "SYSTEM_METRIC",
                "filter_type": "number",
                "filter_op": "in",
                "filter_value": [1, 2],
            },
        },
        {
            "column_id": "traces_count",
            "filter_config": {
                "col_type": "SPAN_ATTRIBUTE",
                "filter_type": "number",
                "filter_op": "in",
                "filter_value": [1, 2],
            },
        },
    ],
)
def test_numeric_membership_is_scoped_to_session_aggregates(filter_item):
    serializer = TraceSessionListQuerySerializer(
        data={
            "filters": json.dumps([_time_filter(), filter_item]),
            "page_number": 0,
            "page_size": 50,
        }
    )
    assert not serializer.is_valid()
    assert "filters" in serializer.errors


@pytest.mark.unit
@pytest.mark.parametrize("column_id", [[], {}])
def test_session_surfaces_reject_non_string_column_ids(column_id):
    malformed = {
        "column_id": column_id,
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "number",
            "filter_op": "in",
            "filter_value": [1, 2],
        },
    }
    serializers = [
        TraceSessionListQuerySerializer(
            data={"filters": json.dumps([malformed]), "page_number": 0}
        ),
        TraceSessionRetrieveQuerySerializer(
            data={"filters": json.dumps([malformed]), "page_number": 0}
        ),
        TraceSessionGraphDataRequestSerializer(
            data={
                "project_id": PROJECT_ID,
                "filters": [malformed],
                "req_data_config": {
                    "id": "session_count",
                    "type": "SYSTEM_METRIC",
                },
            }
        ),
    ]

    for serializer in serializers:
        assert not serializer.is_valid()
        assert "filters" in serializer.errors


@pytest.mark.django_db
def test_session_datetime_is_null_is_exact_empty_without_a_span_read(
    auth_client, observe_project, monkeypatch
):
    statements = []
    query = TrajectDbClient.query

    def recorded(self, sql, *args, **kwargs):
        statements.append(sql)
        return query(self, sql, *args, **kwargs)

    monkeypatch.setattr(TrajectDbClient, "query", recorded)
    filters = [_time_filter(), _time_filter("is_null", None)]
    assert _list_and_graph(auth_client, observe_project, filters) == (set(), 0, 0)
    assert not [sql for sql in statements if "FROM spans" in sql]
