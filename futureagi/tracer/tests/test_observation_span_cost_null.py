"""A span with no known cost is served as null, never as a zero charge.

The cost column stores zero for a span whose price is unknown, and the span's
attributes say so. Span detail and trace detail read that mark by one rule, so
a span shows the same cost in both. A known zero stays zero.

The ClickHouse row layer is faked; the views and the bounded detail readers
run for real.
"""

import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from django.test import override_settings
from rest_framework import status

from tracer.selectors.trace_filter_reads import BoundedFilterPage
from tracer.tests.test_bounded_trace_filter_reads import (
    END,
    PROJECT_ID,
    _attribute_filter,
    _short_time_filter,
)
from tracer.tests.test_detail_identity_collision import _copy, _PhysicalCopies
from tracer.views.observation_span import ObservationSpanView

UNKNOWN = {"fi.cost.kind": "unknown"}
REPORTED = {"fi.cost.kind": "provider_reported"}
NOT_ADDITIVE = {**UNKNOWN, "fi.usage.contribution": "none"}

STARTED = END - timedelta(minutes=1)

LIST_COSTS = [(None, None), (0, 0), (0.0, 0.0), (0.12345678, 0.123457)]


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("stored", "attributes", "expected"),
    [
        pytest.param(0.0, UNKNOWN, None, id="unknown-price"),
        pytest.param(None, {}, None, id="no-stored-cost"),
        pytest.param(0.0, REPORTED, 0.0, id="reported-zero"),
        pytest.param(0.0, {}, 0.0, id="unmarked-zero"),
        pytest.param(0.0, NOT_ADDITIVE, 0.0, id="non-additive-summary"),
        pytest.param(0.125, REPORTED, 0.125, id="reported-cost"),
    ],
)
def test_span_detail_and_trace_detail_serve_the_same_cost(
    auth_client, observe_project, monkeypatch, stored, attributes, expected
):
    trace_id = str(uuid.uuid4())
    row = {
        **_copy(observe_project, trace_id, "root", version=1, kind="llm"),
        "cost": stored,
        "attrs_string": attributes,
    }
    analytics = _PhysicalCopies([row])
    monkeypatch.setattr("tracer.views.trace.V2AnalyticsQueryService", lambda: analytics)
    monkeypatch.setattr(
        "tracer.views.observation_span.V2AnalyticsQueryService", lambda: analytics
    )

    detail = auth_client.get("/tracer/observation-span/root/")
    tree = auth_client.get(f"/tracer/trace/{trace_id}/")

    assert detail.status_code == status.HTTP_200_OK, detail.data
    assert tree.status_code == status.HTTP_200_OK, tree.data
    (root,) = tree.data["result"]["observation_spans"]
    assert detail.data["result"]["observation_span"]["cost"] == expected
    assert root["observation_span"]["cost"] == expected


@pytest.mark.django_db
def test_span_detail_rounds_a_known_cost(auth_client, observe_project, monkeypatch):
    row = {
        **_copy(observe_project, str(uuid.uuid4()), "root", version=1, kind="llm"),
        "cost": 0.12345678,
        "attrs_string": REPORTED,
    }
    analytics = _PhysicalCopies([row])
    monkeypatch.setattr(
        "tracer.views.observation_span.V2AnalyticsQueryService", lambda: analytics
    )

    response = auth_client.get("/tracer/observation-span/root/")

    assert response.status_code == status.HTTP_200_OK, response.data
    assert response.data["result"]["observation_span"]["cost"] == 0.123457


@pytest.mark.unit
@pytest.mark.parametrize(("stored", "expected"), LIST_COSTS)
def test_stored_span_row_keeps_a_missing_cost(stored, expected):
    row = ObservationSpanView()._span_row_from_postgres(
        MagicMock(cost=stored, start_time=STARTED, created_at=STARTED)
    )

    assert row["cost"] == expected


@pytest.mark.unit
@override_settings(CLICKHOUSE_V2={"QUERY_TYPES_V2_ONLY": "SPAN_LIST"})
@pytest.mark.parametrize(("stored", "expected"), LIST_COSTS)
def test_span_list_row_keeps_a_missing_cost(monkeypatch, stored, expected):
    identity = {
        "project_id": PROJECT_ID,
        "trace_id": "trace-a",
        "id": "span-a",
        "start_time": STARTED,
        "created_at": STARTED,
        "observation_type": "llm",
        "service_name": "service-a",
        "_version": 1,
    }
    page = BoundedFilterPage(
        rows=[{**identity, "name": "span-a", "status": "OK", "cost": stored}],
        has_more=False,
        complete=True,
        status="complete",
        error_code=None,
        total_rows_lower_bound=1,
        elapsed_ms=1.0,
        query_count=1,
        rows_returned=1,
        result_payload_bytes=0,
        attempts=(),
    )
    content = {
        **identity,
        "input": "in",
        "output": "out",
        "attributes_extra": "{}",
        "attrs_string": {},
        "attrs_number": {},
        "attrs_bool": {},
    }
    analytics = MagicMock()
    analytics.execute_ch_query.return_value = SimpleNamespace(data=[content])
    eval_configs = MagicMock()
    eval_configs.objects.filter.return_value.select_related.return_value = []
    monkeypatch.setattr("tracer.views.observation_span.CustomEvalConfig", eval_configs)
    monkeypatch.setattr(
        "tracer.views.observation_span.get_annotation_labels_for_project",
        lambda _project_id: [],
    )
    monkeypatch.setattr(
        "tracer.selectors.trace_filter_reads.read_bounded_filter_page",
        lambda **_kwargs: page,
    )
    # No database is behind this test: the organization has no simulation call.
    monkeypatch.setattr(
        "simulate.utils.recording_visibility.organization_has_calls",
        lambda *_args, **_kwargs: False,
    )
    organization = SimpleNamespace(id="org-a")
    request = SimpleNamespace(
        query_params={},
        organization=organization,
        user=SimpleNamespace(organization=organization),
    )

    response = ObservationSpanView()._list_spans_clickhouse(
        request,
        project_id=PROJECT_ID,
        validated_data={
            "filters": [
                _short_time_filter(),
                _attribute_filter("final_status", "Rejected"),
            ],
            "page_number": 0,
            "page_size": 25,
            "allow_sampled": True,
        },
        analytics=analytics,
        org=organization,
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    (listed,) = response.data["result"]["table"]
    assert listed["span_id"] == "span-a"
    assert listed["cost"] == expected
