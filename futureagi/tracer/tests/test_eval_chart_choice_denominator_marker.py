"""Unit tests for choice-eval completed denominator SQL, gaps, and cache marker."""

from datetime import UTC, datetime
from uuid import uuid4

from tracer.services.clickhouse import graph_dispatch
from tracer.services.clickhouse.query_builders.eval_metrics import (
    EvalMetricsRawQueryBuilder,
)
from tracer.tasks import exact_aggregation


def _choices_builder():
    return EvalMetricsRawQueryBuilder(
        project_id=str(uuid4()),
        start_date=datetime(2026, 6, 1, 0, 0, tzinfo=UTC),
        end_date=datetime(2026, 6, 3, 0, 0, tzinfo=UTC),
        interval="day",
        custom_eval_config_id=str(uuid4()),
        eval_output_type="CHOICES",
        eval_name="Quality",
        choices=["Yes", "No"],
    )


def test_choices_query_uses_answered_count_and_nullif_denominator():
    builder = _choices_builder()
    query, params = builder.build()

    assert "AS answered_count" in query
    assert "notEmpty(JSONExtract(output_str_list, 'Array(String)'))" in query
    assert "output_str IN (%(choice_0)s, %(choice_1)s)" in query
    assert "/ nullIf(answered_count, 0) AS `choice_0`" in query
    assert "/ nullIf(answered_count, 0) AS `choice_1`" in query
    assert "greatest(count(" not in query
    assert "count() AS total_count" in query
    assert params["choice_0"] == "Yes"
    assert params["choice_1"] == "No"


def test_choices_format_result_restores_null_gaps_for_empty_and_null_buckets():
    builder = _choices_builder()

    empty_series = builder.format_result([], [])
    assert [s["name"] for s in empty_series] == ["Quality - Yes", "Quality - No"]
    for series in empty_series:
        assert series["data"]
        assert all(pt["value"] is None for pt in series["data"])

    rows = [
        (datetime(2026, 6, 1, 0, 0, tzinfo=UTC), 5, 4, 100.0, 0.0),
        (datetime(2026, 6, 2, 0, 0, tzinfo=UTC), 2, 0, None, None),
    ]
    cols = ["time_bucket", "total_count", "answered_count", "choice_0", "choice_1"]
    formatted = builder.format_result(rows, cols)
    yes_points = {pt["timestamp"]: pt["value"] for pt in formatted[0]["data"]}
    no_points = {pt["timestamp"]: pt["value"] for pt in formatted[1]["data"]}

    assert yes_points["2026-06-01T00:00:00+00:00"] == 100.0
    assert no_points["2026-06-01T00:00:00+00:00"] == 0.0
    assert yes_points["2026-06-02T00:00:00+00:00"] is None
    assert no_points["2026-06-02T00:00:00+00:00"] is None


def test_choice_denominator_marker_rejects_unstamped_and_strips_on_serve():
    field = graph_dispatch.EVAL_CHOICE_DENOMINATOR_FIELD
    done = graph_dispatch.EVAL_CHOICE_DENOMINATOR_COMPLETED

    assert not graph_dispatch._snapshot_counts_completed_choices(
        "observe-eval-graph", {"data": []}
    )
    assert graph_dispatch._snapshot_counts_completed_choices(
        "observe-eval-graph", {"data": [], field: done}
    )

    assert not graph_dispatch._snapshot_counts_completed_choices(
        "observe-eval-chart-series", [{"name": "Yes"}, {"name": "No", field: done}]
    )
    stamped_list = graph_dispatch.stamp_eval_choice_denominator(
        "observe-eval-chart-series", [{"name": "Yes"}, {"name": "No"}]
    )
    assert graph_dispatch._snapshot_counts_completed_choices(
        "observe-eval-chart-series", stamped_list
    )

    stripped_list = graph_dispatch._without_eval_choice_denominator(stamped_list)
    assert all(field not in item for item in stripped_list)

    stripped_dict = graph_dispatch._without_eval_choice_denominator(
        {"data": [], field: done}
    )
    assert field not in stripped_dict


def test_load_exact_payload_stamps_only_eval_chart_namespaces(monkeypatch):
    field = graph_dispatch.EVAL_CHOICE_DENOMINATOR_FIELD
    done = graph_dispatch.EVAL_CHOICE_DENOMINATOR_COMPLETED

    monkeypatch.setattr(
        exact_aggregation,
        "_observe_payload",
        lambda ns, _id: (
            [{"name": "Yes"}] if ns == "observe-eval-chart-series" else {"data": []}
        ),
    )

    series = exact_aggregation._load_exact_payload("observe-eval-chart-series", {})
    assert isinstance(series, list) and series[0][field] == done

    eval_graph = exact_aggregation._load_exact_payload("observe-eval-graph", {})
    assert eval_graph[field] == done

    sys_graph = exact_aggregation._load_exact_payload("observe-system-graph", {})
    assert field not in sys_graph
