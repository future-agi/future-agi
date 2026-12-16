"""Sampling-estimate metadata must survive every dashboard result boundary.

Sampling at ingest is independent of query completeness/exactness. These tests
use no database and deliberately keep query_sampled=False/query_exact=True on
an estimated result: an exact scan can still extrapolate sampled input.
"""

from copy import deepcopy
from datetime import UTC, datetime

import pytest

from tracer.serializers.dashboard import DashboardQueryApiResponseSerializer
from tracer.services.clickhouse.query_builders.dashboard import DashboardQueryBuilder
from tracer.services.clickhouse.v2.query_builders.dashboard import (
    DashboardQueryBuilderV2,
)
from tracer.tests.test_dashboard_sampling_sql import config, expression, metric

pytestmark = pytest.mark.unit
START = datetime(2026, 9, 9, tzinfo=UTC)
END = datetime(2026, 9, 10, tzinfo=UTC)


@pytest.fixture(
    params=[DashboardQueryBuilder, DashboardQueryBuilderV2], ids=["v1", "v2"]
)
def builder_type(request):
    return request.param


def result_metric(name):
    return metric(
        name,
        query_complete=True,
        query_status="complete",
        query_sampled=False,
        query_exact=True,
        query_provenance="exact_snapshot",
    )


@pytest.mark.parametrize(
    "flags,expected",
    [
        ([0, 0], False),
        ([0, 1], True),
        ([1, 0], True),
        ([False, True], True),
        ([None, 0], False),
    ],
)
@pytest.mark.parametrize("period", [False, True])
def test_formatter_ors_all_rows_including_period_rows(
    builder_type, flags, expected, period
):
    item = result_metric("cost")
    builder = builder_type(config([item]))
    builder.include_period_aggregate = period
    rows = [
        {"time_bucket": START, "value": 4.0, "estimated": flags[0]},
        {"time_bucket": END, "value": 12.0, "estimated": flags[1]},
    ]
    if period:
        rows[1]["is_period_aggregate"] = 1
    before = deepcopy((item, rows))
    formatted = builder.format_results([(item, rows)])
    assert formatted.get("estimated", False) is expected
    output = formatted["metrics"][0]
    assert output.get("estimated", False) is expected
    assert output["query_complete"] is True
    # query_exact is stamped later by the view, not by this formatter.
    assert output["query_sampled"] is False
    assert output["query_status"] == "complete"
    assert (item, rows) == before
    points = output["series"][0]["data"]
    assert [point["value"] for point in points if point["value"] is not None] == (
        [4.0] if period else [4.0, 12.0]
    )
    if period:
        assert output["series"][0]["aggregate_value"] == 12.0


@pytest.mark.parametrize("sampled_first", [False, True])
def test_top_level_estimated_is_or_across_metrics_not_last_metric(
    builder_type, sampled_first
):
    builder = builder_type(config())
    raw = [
        (result_metric("cost"), [{"time_bucket": START, "value": 8.0, "estimated": 1}]),
        (
            result_metric("tokens"),
            [{"time_bucket": START, "value": 3.0, "estimated": 0}],
        ),
    ]
    if not sampled_first:
        raw.reverse()
    formatted = builder.format_results(raw)
    assert formatted.get("estimated") is True
    by_name = {item["name"]: item for item in formatted["metrics"]}
    assert by_name["cost"].get("estimated") is True
    assert by_name["tokens"].get("estimated", False) is False


@pytest.mark.parametrize("rows", [[], [{"time_bucket": START, "value": 5.0}]])
def test_legacy_or_empty_rows_do_not_invent_sampling(builder_type, rows):
    formatted = builder_type(config()).format_results([(result_metric("cost"), rows)])
    assert formatted.get("estimated", False) is False
    assert formatted["metrics"][0].get("estimated", False) is False


def test_estimated_in_discarded_breakdown_still_marks_the_metric(
    builder_type, settings
):
    settings.DASHBOARD_BREAKDOWN_MAX_SERIES = 1
    query = config([metric("cost")])
    query["breakdowns"] = [{"name": "model", "type": "system_metric"}]
    rows = [
        {
            "time_bucket": START,
            "breakdown_value": "retained",
            "value": 1000,
            "estimated": 0,
        },
        {
            "time_bucket": START,
            "breakdown_value": "discarded",
            "value": 1,
            "estimated": 1,
        },
    ]
    formatted = builder_type(query).format_results([(result_metric("cost"), rows)])
    item = formatted["metrics"][0]
    assert item["series_truncated"] is True
    assert [series["name"] for series in item["series"]] == ["retained"]
    assert item.get("estimated") is True
    assert formatted.get("estimated") is True


@pytest.mark.parametrize("estimated", [False, True])
def test_serializer_retains_top_level_and_metric_estimated_independently(estimated):
    # Supply the boundary payload directly so a formatter failure cannot mask
    # a missing DRF field; serializer retention is a separate contract.
    payload = {
        "status": True,
        "result": {
            "estimated": estimated,
            "query_complete": True,
            "query_sampled": False,
            "query_exact": True,
            "query_status": "complete",
            "granularity": "day",
            "time_range": {"start": START.isoformat(), "end": END.isoformat()},
            "metrics": [
                {
                    "id": "cost",
                    "name": "cost",
                    "aggregation": "sum",
                    "unit": "$",
                    "estimated": estimated,
                    "query_complete": True,
                    "query_sampled": False,
                    "query_exact": True,
                    "query_status": "complete",
                    "series": [
                        {
                            "name": "total",
                            "data": [{"timestamp": START.isoformat(), "value": 8.0}],
                        }
                    ],
                }
            ],
        },
    }
    data = DashboardQueryApiResponseSerializer(payload).data["result"]
    assert data.get("estimated") is estimated
    assert data["metrics"][0].get("estimated") is estimated
    for output in (data, data["metrics"][0]):
        assert output["query_sampled"] is False
        assert output["query_complete"] is True
        assert output["query_exact"] is True
        assert output["query_status"] == "complete"


@pytest.mark.parametrize("latest_state", [False, True])
@pytest.mark.parametrize("period", [False, True])
@pytest.mark.parametrize("breakdown", [False, True])
def test_v2_combined_weighted_queries_keep_estimate_metadata(
    latest_state, period, breakdown
):
    metrics = [metric("cost"), metric("tokens")]
    query = config(metrics)
    if breakdown:
        query["breakdowns"] = [{"type": "system_metric", "name": "model"}]
    builder = DashboardQueryBuilderV2(query)
    builder.include_period_aggregate = period
    plan = builder.build_compatible_metric_group_query(latest_state=latest_state)
    assert plan is not None, (
        "Adding estimated metadata must not disable compatible metric batching"
    )
    expression(plan.sql, "estimated")
    assert (
        "fi.sampling.ratio" in plan.sql or "fi.sampling.ratio" in plan.params.values()
    )
    assert plan.has_breakdown is breakdown
    row = {
        "time_bucket": START,
        "estimated": 1,
        **{
            column: (index + 1) * 8.0 for index, column in enumerate(plan.value_columns)
        },
    }
    if period:
        row["is_period_aggregate"] = 1
        assert "GROUPING SETS" in plan.sql
    if breakdown:
        row["breakdown_value"] = "model-a"
    complete, results = builder.metric_group_results(plan, [row])
    assert complete is True
    assert len(results) == 2
    for index, (info, rows) in enumerate(results):
        assert rows[0].get("estimated") == 1
        assert rows[0]["value"] == (index + 1) * 8.0
        assert info["query_sampled"] is False
        assert info["query_complete"] is True
        assert info["query_status"] == "complete"
        if period:
            assert rows[0]["is_period_aggregate"] == 1
        if breakdown:
            assert rows[0]["breakdown_value"] == "model-a"
    formatted = builder.format_results(results)
    serialized = DashboardQueryApiResponseSerializer(
        {"status": True, "result": formatted}
    ).data["result"]
    assert serialized.get("estimated") is True
    assert all(item.get("estimated") is True for item in serialized["metrics"])
    assert all(item["query_sampled"] is False for item in serialized["metrics"])
