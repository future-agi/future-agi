"""Regression coverage for trace-scoped OTel span identities in span lists."""

import inspect
from datetime import datetime
from types import SimpleNamespace

import pytest

from tracer.selectors.trace_filter_reads import BoundedFilterPage
from tracer.services.trajectdb.query_builders.span_list import SpanListQueryBuilder
from tracer.services.trajectdb.span_selectors import merge_content_rows
from tracer.views import observation_span as observation_span_view
from tracer.views.observation_span import ObservationSpanView

PROJECT_ID = "11111111-1111-1111-1111-111111111111"
CONFIG_ID = "22222222-2222-2222-2222-222222222222"
LABEL_ID = "33333333-3333-3333-3333-333333333333"


def _builder() -> SpanListQueryBuilder:
    return SpanListQueryBuilder(
        project_id=PROJECT_ID,
        eval_config_ids=[CONFIG_ID],
        annotation_label_ids=[LABEL_ID],
    )


class _EmptyConfigQuery:
    def filter(self, *args, **kwargs):
        return self

    def select_related(self, *args):
        return []


class _BoundedNonObserveBuilder:
    def __init__(self, **kwargs):
        self.kwargs = kwargs

    def bounded_filter_degraded_error_code(self):
        return None

    def supports_bounded_filter_scan(self):
        return True


class _NoQueryAnalytics:
    def execute(self, *args, **kwargs):
        raise AssertionError(
            "incomplete or empty bounded pages must not query enrichment"
        )


def _bounded_page(*, rows, complete):
    return BoundedFilterPage(
        rows=rows,
        has_more=False,
        complete=complete,
        status="complete" if complete else "degraded",
        error_code=None if complete else "read_budget_exceeded",
        total_rows_lower_bound=len(rows),
        elapsed_ms=750.0,
        query_count=2,
        rows_returned=len(rows),
        result_payload_bytes=0,
        attempts=(),
    )


def _run_non_observe_bounded_page(monkeypatch, page):
    monkeypatch.setattr(
        observation_span_view,
        "SpanListQueryBuilderV2",
        _BoundedNonObserveBuilder,
    )
    monkeypatch.setattr(
        "tracer.selectors.trace_filter_reads.read_bounded_filter_page",
        lambda **_kwargs: page,
    )
    monkeypatch.setattr(
        observation_span_view,
        "CustomEvalConfig",
        SimpleNamespace(objects=_EmptyConfigQuery()),
    )
    monkeypatch.setattr(
        observation_span_view,
        "get_annotation_labels_for_project",
        lambda _project_id: [],
    )
    monkeypatch.setattr(observation_span_view, "get_default_span_config", lambda: [])
    monkeypatch.setattr(
        observation_span_view,
        "update_column_config_based_on_eval_config",
        lambda config, _evals: config,
    )
    monkeypatch.setattr(
        observation_span_view,
        "update_span_column_config_based_on_annotations",
        lambda config, _labels, **_kwargs: config,
    )

    return ObservationSpanView()._list_spans_non_observe_clickhouse(
        request=SimpleNamespace(),
        project_version_id="44444444-4444-4444-4444-444444444444",
        project_version=SimpleNamespace(project_id=PROJECT_ID),
        analytics=_NoQueryAnalytics(),
        validated_data={
            "filters": [
                {
                    "column_id": "final_status",
                    "filter_config": {
                        "filter_type": "text",
                        "filter_op": "equals",
                        "filter_value": "Rejected",
                        "col_type": "SPAN_ATTRIBUTE",
                    },
                }
            ],
            "page_number": 0,
            "page_size": 25,
        },
    )


@pytest.mark.unit
def test_non_observe_list_has_no_pg_telemetry_fallback():
    source = inspect.getsource(ObservationSpanView.list_spans)

    assert "_list_spans_postgres" not in source


@pytest.mark.unit
def test_content_merge_does_not_cross_trace_or_physical_span():
    first = datetime(2026, 7, 30, 12, 0)
    second = datetime(2026, 7, 30, 12, 1)
    rows = [
        {
            "project_id": "project-a",
            "trace_id": "trace-a",
            "id": "shared",
            "start_time": first,
        },
        {
            "project_id": "project-a",
            "trace_id": "trace-b",
            "id": "shared",
            "start_time": first,
        },
        {
            "project_id": "project-a",
            "trace_id": "trace-a",
            "id": "shared",
            "start_time": second,
        },
    ]
    content = [
        {
            "project_id": "project-a",
            "trace_id": "trace-a",
            "id": "shared",
            "start_time": first,
            "input": "a-first",
        },
        {
            "project_id": "project-a",
            "trace_id": "trace-b",
            "id": "shared",
            "start_time": first,
            "input": "b-first",
        },
        {
            "project_id": "project-a",
            "trace_id": "trace-a",
            "id": "shared",
            "start_time": second,
            "input": "a-second",
        },
    ]

    merge_content_rows(
        rows,
        content,
        id_key=("project_id", "trace_id", "id", "start_time"),
        keys=("input",),
    )

    assert [row["input"] for row in rows] == ["a-first", "b-first", "a-second"]


