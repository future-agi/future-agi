"""Dashboard metric reads: the newest version of a span decides, and its filters.

The reads run on the TrajectDB of the settings, over a project of their own.
"""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
from rest_framework.response import Response

from tracer.services.dashboard_result import with_series_shown
from tracer.services.trajectdb.query_builders.dashboard_view_helpers import (
    DashboardQueryBuilder,
)
from tracer.services.trajectdb.query_service import TrajectDbQueryService
from tracer.services.trajectdb.writers.deletes import delete_spans
from tracer.tests._tdb_seed import seed_span, seed_spans
from tracer.views.dashboard import (
    DashboardWidgetViewSet,
    _normalize_dashboard_query_filters,
)

WORKSPACE = "22222222-2222-4222-8222-222222222222"
ORGANIZATION = "33333333-3333-4333-8333-333333333333"
END = datetime(2026, 9, 4, 12, tzinfo=UTC)
START, STOP = END.replace(minute=15), END.replace(minute=30)
_COMPLETE = {"query_complete": True, "query_status": "complete", "query_sampled": False}


def _cached_metric(aggregation, series_count, series_total):
    return {
        "id": f"latency_ms_{aggregation}",
        "name": "latency_ms",
        "aggregation": aggregation,
        "unit": "ms",
        "series": [{"name": f"s-{i}", "data": []} for i in range(series_count)],
        "series_total": series_total,
        "series_truncated": series_count < series_total,
        **_COMPLETE,
    }


@pytest.mark.unit
@pytest.mark.parametrize(
    "data",
    [
        {"status": False, "result": "Invalid dashboard query."},
        {"status": True, "result": {"query_status": "pending"}},
        {"status": True, "result": {"metrics": []}},
    ],
)
def test_executor_passes_errors_and_metricless_payloads_through(data):
    inner = Response(deepcopy(data), status=400 if not data["status"] else 200)
    with patch.object(
        DashboardWidgetViewSet, "_execute_ch_query_config_inner", return_value=inner
    ):
        response = DashboardWidgetViewSet()._execute_ch_query_config(
            {}, SimpleNamespace(id=WORKSPACE, organization_id=ORGANIZATION)
        )

    assert response is inner
    assert response.data == data


@pytest.mark.unit
def test_with_series_shown_counts_returned_series_without_mutating_input():
    capped = _cached_metric("avg", 3, 150)
    plain = {"id": "no-count", "series": [{"name": "total", "data": []}]}
    result = {"metrics": [capped, plain], **_COMPLETE}
    original = deepcopy(result)

    shaped = with_series_shown(result)

    assert shaped["metrics"][0]["series_shown"] == 3
    assert "series_shown" not in shaped["metrics"][1]
    assert {k: v for k, v in shaped.items() if k != "metrics"} == _COMPLETE
    assert result == original
    for untouched in (None, "error", {"query_status": "pending"}):
        assert with_series_shown(untouched) is untouched


# -- on stored spans ------------------------------------------------------------


class _Roots:
    """Roots of one project, each a trace of its own."""

    def __init__(self):
        self.project = str(uuid4())

    def span(self, name, latency, *, at=END.replace(minute=20), **fields):
        return {
            "project_id": self.project,
            "trace_id": f"{self.project}-{name}",
            "id": f"{self.project}-{name}",
            "observation_type": "llm",
            "name": "call",
            "status": "OK",
            "latency_ms": latency,
            "start_time": at,
            "end_time": at + timedelta(milliseconds=latency or 0),
            **fields,
        }

    def average(self, item=None, *, per_metric=False):
        """The mean latency of the roots in the window; None without any."""
        filters = [item] if item else []
        config = {
            "project_ids": [self.project],
            "organization_id": ORGANIZATION,
            "workspace_id": WORKSPACE,
            "granularity": "day",
            "time_range": {
                "custom_start": START.isoformat(),
                "custom_end": STOP.isoformat(),
            },
            "filters": [] if per_metric else filters,
            "breakdowns": [],
            "metrics": [
                {
                    "id": "latency",
                    "name": "latency",
                    "type": "system_metric",
                    "source": "traces",
                    "aggregation": "avg",
                    "filters": filters if per_metric else [],
                }
            ],
        }
        builder = DashboardQueryBuilder(_normalize_dashboard_query_filters(config))
        sql, params = builder.build_metric_query(builder.metrics[0])
        found = TrajectDbQueryService().execute(sql, params).as_dicts()
        assert len(found) <= 1
        return found[0]["value"] if found else None


def _attribute(key, kind, operation, value):
    return {
        "column_id": key,
        "filter_config": {
            "col_type": "SPAN_ATTRIBUTE",
            "filter_type": kind,
            "filter_op": operation,
            "filter_value": value,
        },
    }


@pytest.mark.django_db
def test_the_newest_version_of_a_span_decides_whether_and_what_it_counts():
    roots = _Roots()
    seed_spans(
        [
            roots.span("stays", 10),
            roots.span("moved away", 1000),
            roots.span("moved in", 1000, at=START - timedelta(minutes=5)),
            roots.span("now a child", 1000),
            roots.span("deleted", 1000),
            roots.span("a child", 1000, parent_span_id="parent"),
            roots.span("at the start", 30, at=START),
            roots.span("at the end", 1000, at=STOP),
            {**roots.span("stays", 1000), "project_id": str(uuid4())},
        ]
    )
    seed_span(roots.span("moved away", 1000, at=STOP + timedelta(minutes=10)))
    seed_span(roots.span("moved in", 50))
    seed_span(roots.span("now a child", 1000, parent_span_id="parent"))
    gone = f"{roots.project}-deleted"
    delete_spans([(roots.project, gone, gone)])
    assert roots.average() == (10 + 50 + 30) / 3


@pytest.mark.django_db
@pytest.mark.parametrize("per_metric", [False, True])
@pytest.mark.parametrize(
    "kind,operation,value,kept",
    [
        ("boolean", "equals", False, {"zero"}),
        ("boolean", "equals", True, {"one"}),
        ("number", "equals", 0, {"zero"}),
        # Another value is asked for: a span without one has none.
        ("boolean", "not_equals", True, {"zero"}),
        ("number", "not_equals", 1, {"zero"}),
        ("text", "not_in", ["one"], {"zero", "other"}),
        ("text", "not_contains", "one", {"zero", "other"}),
        ("boolean", "is_null", None, {"other", "cleared"}),
        ("boolean", "is_not_null", None, {"zero", "one"}),
    ],
)
def test_an_attribute_filter_reads_the_type_it_names(
    per_metric, kind, operation, value, kept
):
    roots = _Roots()
    latency = {"zero": 10, "one": 30, "other": 70, "cleared": 150}
    values = {
        "zero": {"flag": False, "count": 0, "word": "zero"},
        "one": {"flag": True, "count": 1, "word": "one"},
        "other": {"word": "other"},
        "cleared": {},
    }
    seed_span(roots.span("cleared", 150, span_attributes=values["one"]))
    seed_spans(
        roots.span(name, latency[name], span_attributes=values[name]) for name in latency
    )
    key = {"boolean": "flag", "number": "count", "text": "word"}[kind]
    item = _attribute(key, kind, operation, value)
    found = roots.average(item, per_metric=per_metric)
    assert found == sum(latency[name] for name in kept) / len(kept)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "key,kind,operation,value,expected",
    [
        ("metadata.retry_count", "number", "greater_than", 2, ("three", "seven")),
        ("metadata.retry_count", "number", "less_than", 3, ("zero", "two")),
        ("metadata.retry_count", "number", "between", [2, 3], ("two", "three")),
        ("metadata.vip", "boolean", "equals", True, ("two", "seven")),
        ("metadata.vip", "boolean", "equals", False, ("three",)),
    ],
)
def test_dotted_metadata_scalars_filter_by_their_value(
    key, kind, operation, value, expected
):
    """TH-11542. A missing or an undotted key never matches."""
    roots = _Roots()
    seeds = {
        "zero": ({"metadata.retry_count": 0}, 10),
        "two": ({"metadata.retry_count": 2, "metadata.vip": True}, 20),
        "three": ({"metadata.retry_count": 3, "metadata.vip": False}, 40),
        "seven": ({"metadata.retry_count": 7, "metadata.vip": True}, 80),
        "missing": ({}, 160),
        "undotted": ({"retry_count": 1, "vip": True}, 640),
    }
    seed_spans(
        roots.span(name, latency, span_attributes=values)
        for name, (values, latency) in seeds.items()
    )
    found = roots.average(_attribute(key, kind, operation, value))
    assert found == sum(seeds[name][1] for name in expected) / len(expected)
