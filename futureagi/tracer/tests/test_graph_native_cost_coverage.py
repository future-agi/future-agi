"""Monetary coverage through actual graph queries, reducers and API boundaries.

Real SQL cases require the parent's owned CH25 sidecar; no embedded fallback,
provider keys, SQL rewriting, or external model calls are involved.
"""

from datetime import UTC, datetime, timedelta
from inspect import unwrap
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


START = datetime(2026, 10, 20, 12, tzinfo=UTC)
END = START + timedelta(hours=2)
PROJECT = "00000000-0000-4000-8000-000000000061"
ORG = "00000000-0000-4000-8000-000000000062"
USER = "00000000-0000-4000-8000-000000000063"
FILTERS = [
    {
        "column_id": "start_time",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [START, END],
        },
    }
]
PARTIAL = {
    "status": "partial",
    "known_subtotal": 1.25,
    "known_fact_count": 1,
    "unknown_fact_count": 1,
}
UNKNOWN = {
    "status": "unknown",
    "known_subtotal": 0.0,
    "known_fact_count": 0,
    "unknown_fact_count": 1,
}


@pytest.mark.unit
def test_project_http_moves_companion_beside_legacy_bundle(monkeypatch):
    from tracer.views import project as views

    timestamp = START.isoformat()
    payload = {
        "cost": [
            {
                "timestamp": timestamp,
                "value": 0.625,
                "cost": 0.625,
                "cost_coverage": PARTIAL,
            }
        ],
        "query_complete": True,
        "query_status": "complete",
        "query_sampled": False,
    }
    monkeypatch.setattr(views, "get_all_system_metrics", lambda **_: payload)
    monkeypatch.setattr(
        views, "bind_request_my_annotations_principal", lambda _, filters: filters
    )
    view = views.ProjectView()
    view._get_project_in_scope = Mock(return_value=SimpleNamespace(organization_id=ORG))
    request = SimpleNamespace(
        validated_query_data={
            "project_id": PROJECT,
            "interval": "hour",
            "filters": FILTERS,
        }
    )
    response = unwrap(views.ProjectView.get_graph_data)(view, request)
    assert response.status_code == 200
    result = response.data["result"]
    assert result["cost_coverage"] == [{"timestamp": timestamp, **PARTIAL}]
    assert result["system_metrics"]["cost"] == [
        {"timestamp": timestamp, "value": 0.625, "cost": 0.625}
    ]


class NativeAnalytics:
    supports_per_query_read_settings = True

    def __init__(self, client):
        self.client = client
        self.queries = []

    def execute_ch_query(self, query, params, *, timeout_ms=None, settings=None):
        self.queries.append(query)
        rows, columns = self.client.execute(
            query, params, with_column_types=True, settings=settings or {}
        )
        names = [name for name, _ in columns]
        return SimpleNamespace(
            data=[dict(zip(names, row, strict=True)) for row in rows], columns=names
        )


def insert_span(
    client,
    *,
    span_id,
    cost=0.0,
    attrs=None,
    tokens=120,
    kind="llm",
    version=1,
    deleted=0,
    start=START,
    project=PROJECT,
    parent="",
    trace=None,
    user=USER,
    name="chat",
    prompt_tokens=None,
    completion_tokens=0,
    service="",
):
    row = {
        "project_id": project,
        "end_user_id": user,
        "trace_id": trace or span_id,
        "id": span_id,
        "parent_span_id": parent,
        "name": name,
        "observation_type": kind,
        "service_name": service,
        "start_time": start,
        "cost": cost,
        "total_tokens": tokens,
        "prompt_tokens": tokens if prompt_tokens is None else prompt_tokens,
        "completion_tokens": completion_tokens,
        "attrs_string": attrs or {},
        "_version": version,
        "is_deleted": deleted,
    }
    client.execute(
        f"INSERT INTO spans ({', '.join(row)}) VALUES", [tuple(row.values())]
    )


