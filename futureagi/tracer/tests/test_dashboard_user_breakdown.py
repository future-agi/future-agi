"""Dashboard user-breakdown queries and result formatting omit unset users.

When a dashboard widget breaks down by ``user``, spans without an end user
(``end_user_id IS NULL`` or the nil UUID) previously produced a ``None`` row
in both charts and tables. These unit tests verify that system, custom
attribute, and eval queries filter out unset-user rows in SQL and that
``format_results`` also omits missing-user breakdown rows defensively.
"""

from datetime import datetime
from typing import Any

import pytest

from tracer.services.clickhouse.query_builders.dashboard import DashboardQueryBuilder
from tracer.services.clickhouse.v2.query_builders.dashboard import (
    DashboardQueryBuilderV2,
)

pytestmark = pytest.mark.unit

NIL_UUID = "00000000-0000-0000-0000-000000000000"
PROJECT_ID = "11111111-1111-4111-8111-111111111111"
ORG_ID = "22222222-2222-4222-8222-222222222222"
WORKSPACE_ID = "33333333-3333-4333-8333-333333333333"
EVAL_TEMPLATE_ID = "44444444-4444-4444-8444-444444444444"
LABEL_ID = "55555555-5555-4555-8555-555555555555"

NON_EMPTY_USER_PREDICATE = (
    f"(isNotNull(end_user_id) AND end_user_id != toUUID('{NIL_UUID}'))"
)
QUALIFIED_NON_EMPTY_USER_PREDICATE = (
    f"(isNotNull(s.end_user_id) AND s.end_user_id != toUUID('{NIL_UUID}'))"
)


@pytest.fixture(
    params=[DashboardQueryBuilder, DashboardQueryBuilderV2],
    ids=["legacy", "v2"],
)
def builder_cls(request: pytest.FixtureRequest) -> type[DashboardQueryBuilder]:
    return request.param


def _base_config(
    metrics: list[dict[str, Any]],
    breakdowns: list[dict[str, Any]],
    *,
    filters: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "project_ids": [PROJECT_ID],
        "organization_id": ORG_ID,
        "workspace_id": WORKSPACE_ID,
        "granularity": "day",
        "time_range": {
            "custom_start": "2025-01-01T00:00:00+00:00",
            "custom_end": "2025-01-02T23:59:59+00:00",
        },
        "metrics": metrics,
        "filters": filters or [],
        "breakdowns": breakdowns,
    }


def _outer_where(sql: str) -> str:
    """Return the outer query WHERE clause before GROUP BY."""
    after_where = sql.rsplit("\nWHERE ", 1)[1]
    return after_where.split("\nGROUP BY ", 1)[0]


def test_system_metric_user_breakdown_filters_unset_users(
    builder_cls: type[DashboardQueryBuilder],
) -> None:
    config = _base_config(
        [
            {
                "id": "latency",
                "name": "latency",
                "type": "system_metric",
                "aggregation": "avg",
            }
        ],
        [{"type": "system_metric", "name": "user"}],
    )
    builder = builder_cls(config)
    sql, _, _ = builder.build_all_queries()[0]

    assert NON_EMPTY_USER_PREDICATE in _outer_where(sql)
    [bd_info] = builder._resolve_all_breakdowns({})
    assert bd_info["presence_predicate"] == NON_EMPTY_USER_PREDICATE


def test_legacy_user_breakdown_uses_assume_not_null_dict_lookup() -> None:
    config = _base_config(
        [
            {
                "id": "span_count",
                "name": "span_count",
                "type": "system_metric",
                "aggregation": "count",
            }
        ],
        [{"type": "system_metric", "name": "user"}],
    )
    sql, _, _ = DashboardQueryBuilder(config).build_all_queries()[0]

    assert "assumeNotNull(end_user_id)" in sql.split("\nFROM ", 1)[0]
    assert NON_EMPTY_USER_PREDICATE in _outer_where(sql)


def test_user_breakdown_handles_uppercase_and_id_only_shape(
    builder_cls: type[DashboardQueryBuilder],
) -> None:
    metric = {
        "id": "span_count",
        "name": "span_count",
        "type": "system_metric",
        "aggregation": "count",
    }
    for breakdown in (
        {"type": "system_metric", "name": "User"},
        {"type": "system_metric", "id": "user"},
    ):
        config = _base_config([metric], [breakdown])
        sql, _, _ = builder_cls(config).build_all_queries()[0]
        assert NON_EMPTY_USER_PREDICATE in _outer_where(sql)


def test_non_user_system_breakdown_does_not_add_user_predicate(
    builder_cls: type[DashboardQueryBuilder],
) -> None:
    config = _base_config(
        [
            {
                "id": "latency",
                "name": "latency",
                "type": "system_metric",
                "aggregation": "avg",
            }
        ],
        [{"type": "system_metric", "name": "model"}],
    )
    builder = builder_cls(config)
    sql, _, _ = builder.build_all_queries()[0]

    assert "end_user_id" not in _outer_where(sql)
    [bd_info] = builder._resolve_all_breakdowns({})
    assert "presence_predicate" not in bd_info


def test_annotation_and_user_multi_breakdown_qualifies_predicate(
    builder_cls: type[DashboardQueryBuilder],
) -> None:
    config = _base_config(
        [
            {
                "id": "latency",
                "name": "latency",
                "type": "system_metric",
                "aggregation": "avg",
            }
        ],
        [
            {
                "type": "annotation_metric",
                "label_id": LABEL_ID,
                "name": LABEL_ID,
                "output_type": "text",
            },
            {"type": "system_metric", "name": "user"},
        ],
    )
    sql, _, _ = builder_cls(config).build_all_queries()[0]

    assert QUALIFIED_NON_EMPTY_USER_PREDICATE in _outer_where(sql)


def test_custom_attribute_metric_user_breakdown_filters_unset_users(
    builder_cls: type[DashboardQueryBuilder],
) -> None:
    config = _base_config(
        [
            {
                "id": "custom_score",
                "name": "custom_score",
                "type": "custom_attribute",
                "attribute_key": "custom.score",
                "attribute_type": "number",
                "aggregation": "avg",
            }
        ],
        [{"type": "system_metric", "name": "user"}],
    )
    sql, _, _ = builder_cls(config).build_all_queries()[0]

    assert NON_EMPTY_USER_PREDICATE in _outer_where(sql)


def test_eval_metric_user_breakdown_filters_unmatched_and_unset_users(
    builder_cls: type[DashboardQueryBuilder],
) -> None:
    config = _base_config(
        [
            {
                "id": EVAL_TEMPLATE_ID,
                "name": EVAL_TEMPLATE_ID,
                "config_id": EVAL_TEMPLATE_ID,
                "type": "eval_metric",
                "output_type": "SCORE",
                "aggregation": "avg",
            }
        ],
        [{"type": "system_metric", "name": "user"}],
    )
    sql, _, _ = builder_cls(config).build_all_queries()[0]
    outer_where = _outer_where(sql)
    select_clause = sql.split("\nFROM ", 1)[0]

    assert "ifNull(s.span_matched, 0) = 1" in outer_where
    assert QUALIFIED_NON_EMPTY_USER_PREDICATE in outer_where
    assert "'(not set)'" not in select_clause
    assert "AS breakdown_value" in select_clause


def test_format_results_omits_null_empty_and_nil_user_rows(
    builder_cls: type[DashboardQueryBuilder],
) -> None:
    metric = {
        "id": "latency",
        "name": "latency",
        "type": "system_metric",
        "aggregation": "avg",
    }
    config = _base_config([metric], [{"type": "system_metric", "name": "user"}])
    rows = [
        {
            "time_bucket": datetime(2025, 1, 1),
            "value": 100.0,
            "breakdown_value": None,
        },
        {
            "time_bucket": datetime(2025, 1, 1),
            "value": 120.0,
            "breakdown_value": "",
        },
        {
            "time_bucket": datetime(2025, 1, 1),
            "value": 130.0,
            "breakdown_value": NIL_UUID,
        },
        {
            "time_bucket": datetime(2025, 1, 1),
            "value": 200.0,
            "breakdown_value": "alice@example.com",
        },
        {
            "time_bucket": datetime(2025, 1, 2),
            "value": 250.0,
            "breakdown_value": "bob@example.com",
        },
    ]
    result = builder_cls(config).format_results([(metric, rows)])
    series_names = [series["name"] for series in result["metrics"][0]["series"]]

    assert "None" not in series_names
    assert "" not in series_names
    assert NIL_UUID not in series_names
    assert set(series_names) == {"alice@example.com", "bob@example.com"}


def test_format_results_preserves_literal_none_string_username(
    builder_cls: type[DashboardQueryBuilder],
) -> None:
    metric = {
        "id": "latency",
        "name": "latency",
        "type": "system_metric",
        "aggregation": "avg",
    }
    config = _base_config([metric], [{"type": "system_metric", "name": "user"}])
    rows = [
        {
            "time_bucket": datetime(2025, 1, 1),
            "value": 50.0,
            "breakdown_value": None,
        },
        {
            "time_bucket": datetime(2025, 1, 1),
            "value": 75.0,
            "breakdown_value": "None",
        },
    ]
    result = builder_cls(config).format_results([(metric, rows)])
    series = result["metrics"][0]["series"]

    assert [item["name"] for item in series] == ["None"]
    assert series[0]["data"][0]["value"] == 75.0


def test_format_results_falls_back_to_empty_total_when_only_null_users(
    builder_cls: type[DashboardQueryBuilder],
) -> None:
    metric = {
        "id": "latency",
        "name": "latency",
        "type": "system_metric",
        "aggregation": "avg",
    }
    config = _base_config([metric], [{"type": "system_metric", "name": "user"}])
    rows = [
        {
            "time_bucket": datetime(2025, 1, 1),
            "value": 100.0,
            "breakdown_value": None,
        }
    ]
    result = builder_cls(config).format_results([(metric, rows)])
    series = result["metrics"][0]["series"]

    assert [item["name"] for item in series] == ["total"]
    assert all(point["value"] is None for point in series[0]["data"])


def test_format_results_omits_missing_user_in_multi_breakdown(
    builder_cls: type[DashboardQueryBuilder],
) -> None:
    metric = {
        "id": "latency",
        "name": "latency",
        "type": "system_metric",
        "aggregation": "avg",
    }
    config = _base_config(
        [metric],
        [
            {"type": "system_metric", "name": "model"},
            {"type": "system_metric", "name": "user"},
        ],
    )
    rows = [
        {
            "time_bucket": datetime(2025, 1, 1),
            "value": 10.0,
            "breakdown_value": None,
        },
        {
            "time_bucket": datetime(2025, 1, 1),
            "value": 20.0,
            "breakdown_value": "gpt-4 / ",
        },
        {
            "time_bucket": datetime(2025, 1, 1),
            "value": 30.0,
            "breakdown_value": f"gpt-4 / {NIL_UUID}",
        },
        {
            "time_bucket": datetime(2025, 1, 1),
            "value": 40.0,
            "breakdown_value": "gpt-4 / alice@example.com",
        },
    ]
    result = builder_cls(config).format_results([(metric, rows)])
    series_names = [series["name"] for series in result["metrics"][0]["series"]]

    assert series_names == ["gpt-4 / alice@example.com"]


def test_format_results_keeps_non_user_breakdown_behavior_unchanged(
    builder_cls: type[DashboardQueryBuilder],
) -> None:
    metric = {
        "id": "latency",
        "name": "latency",
        "type": "system_metric",
        "aggregation": "avg",
    }
    config = _base_config([metric], [{"type": "system_metric", "name": "model"}])
    rows = [
        {
            "time_bucket": datetime(2025, 1, 1),
            "value": 100.0,
            "breakdown_value": None,
        },
        {
            "time_bucket": datetime(2025, 1, 1),
            "value": 200.0,
            "breakdown_value": "gpt-4",
        },
    ]
    result = builder_cls(config).format_results([(metric, rows)])
    series_names = [series["name"] for series in result["metrics"][0]["series"]]

    assert set(series_names) == {"None", "gpt-4"}
