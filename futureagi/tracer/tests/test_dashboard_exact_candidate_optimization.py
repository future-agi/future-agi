"""Offline dashboard SQL/dispatch regressions, not ClickHouse/SLO qualification.

Values and aggregates are synthetic. Native parity uses disposable in-process
chdb tables only; no network services, authentication, rollups, or production data.
"""

import re
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from threading import Lock
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.conf import settings
from rest_framework.response import Response

from tracer.services.trajectdb.query_builders.dashboard import DashboardQueryBuilderV2
from tracer.services.dashboard_result import with_series_shown
from tracer.views import dashboard as view
from tracer.views.dashboard import (
    DashboardWidgetViewSet,
    _normalize_dashboard_query_filters,
)

pytestmark = pytest.mark.unit
PROJECT = "11111111-1111-4111-8111-111111111111"
WORKSPACE = "22222222-2222-4222-8222-222222222222"
ORGANIZATION = "33333333-3333-4333-8333-333333333333"
END = datetime(2026, 9, 4, 12, tzinfo=UTC)
DRIVER_CONTEXT = SimpleNamespace(
    server_info=SimpleNamespace(get_timezone=lambda: "UTC")
)


@pytest.fixture(autouse=True, scope="session")
def _drop_legacy_ch_spans_mvs():
    """Disable the repository's integration DDL for this offline suite."""
    yield


@pytest.fixture(autouse=True, scope="session")
def _ensure_test_score_tenant_column():
    """Disable the repository's integration DDL for this offline suite."""
    yield


def _filter(key, values):
    return {
        "column_id": key,
        "filter_config": {
            "col_type": "SPAN_ATTRIBUTE",
            "filter_type": "text",
            "filter_op": "in",
            "filter_value": values,
            "attribute_value_types": ["string"] * len(values),
        },
    }


def _config(*, days=30, filtered=True, breakdown="measurement", aggregations=("avg",)):
    return {
        "project_ids": [PROJECT],
        "time_range": {
            "custom_start": (END - timedelta(days=days)).isoformat(),
            "custom_end": END.isoformat(),
        },
        "granularity": "day",
        "metrics": [
            {
                "id": f"latency_ms_{aggregation}",
                "name": "latency_ms",
                "type": "custom_attribute",
                "source": "traces",
                "attribute_key": "latency_ms",
                "attribute_type": "number",
                "aggregation": aggregation,
            }
            for aggregation in aggregations
        ],
        "filters": [
            _filter("company_id", [str(10000001 + index) for index in range(42)]),
            _filter("prompt_slug", [f"fixture_prompt_{index}" for index in range(7)]),
        ]
        if filtered
        else [],
        "breakdowns": [
            {
                "name": breakdown,
                "type": "custom_attribute",
                "source": "traces",
                "attribute_type": "string",
            }
        ],
    }


def _builder(config):
    builder = DashboardQueryBuilderV2(_normalize_dashboard_query_filters(config))
    builder._latest_state_spans_required = True
    return builder


def _execute(config, *, worker=False, failure=None, rows=None, cached=None):
    scope = MagicMock()
    scope.filter.return_value = scope
    scope.count.return_value = len(config["project_ids"])
    scope.values_list.return_value = []
    fetch = MagicMock(return_value=rows or [], side_effect=failure)
    with (
        patch(
            "tracer.views.dashboard._materialize_dashboard_query_scope",
            side_effect=lambda config, *_args, **_kwargs: config,
        ),
        patch(
            "tracer.views.dashboard._bind_dashboard_annotation_completeness",
            side_effect=lambda config, *_args, **_kwargs: config,
        ),
        patch(
            "tracer.views.dashboard._project_queryset_for_dashboard_scope",
            return_value=scope,
        ),
        patch("tracer.views.dashboard.Project.objects.filter", return_value=scope),
        patch(
            "tracer.views.dashboard.V2AnalyticsQueryService", return_value=MagicMock()
        ),
        patch("tracer.views.dashboard._fetch_exact_dashboard_rows", fetch),
        patch(
            "tracer.views.dashboard.read_or_schedule_exact_snapshot",
            return_value=cached,
        ) as cache,
        patch(
            "tracer.views.dashboard._read_dashboard_rollup_fast_path",
            side_effect=AssertionError("exact trace query used stale rollup"),
        ),
    ):
        response = DashboardWidgetViewSet()._execute_ch_query_config(
            config,
            SimpleNamespace(id=WORKSPACE, organization_id=ORGANIZATION),
            _exact_worker=worker,
        )
    return response, fetch, cache


def _without_period_aggregate(sql):
    sql = sql.replace(", GROUPING(time_bucket) AS is_period_aggregate", "")
    sql = re.sub(
        r"GROUP BY GROUPING SETS \(\(([^()]*)\), \([^()]*\)\)", r"GROUP BY \1", sql
    )
    return re.sub(r"optimize_aggregation_in_order = \d", "", sql)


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
            _config(), SimpleNamespace(id=WORKSPACE, organization_id=ORGANIZATION)
        )

    assert response is inner
    assert response.data == data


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


def _partial_group_config():
    config = _config(filtered=False, aggregations=("p25", "p50"))
    a = config["metrics"]
    b = [
        dict(a[0], id="b_avg", attribute_key="company_id", aggregation="avg"),
        dict(a[1], id="b_min", attribute_key="company_id", aggregation="min"),
    ]
    c = dict(
        a[0],
        id="empty_outlier",
        attribute_key="missing_fixture_metric",
        aggregation="max",
    )
    config["metrics"] = [a[0], b[0], c, a[1], b[1]]
    for index, metric in enumerate(config["metrics"]):
        metric["display_name"] = f"Display {index}"
    return config


def _prepare_partial_groups(config):
    builder = _builder(config)
    # Mirrors the view's trace-only builder, which adds the window grouping set.
    builder.include_period_aggregate = True
    return builder, view.DashboardViewSet._prepare_metric_queries(builder)


def test_disjoint_groups_one_compile_per_metric_and_no_extra_root():
    config = _partial_group_config()
    before = deepcopy(config)
    builder = _builder(config)
    with patch.object(
        builder, "build_metric_query", wraps=builder.build_metric_query
    ) as compile_metric:
        queries = view.DashboardViewSet._prepare_metric_queries(builder)
        groups = builder.group_prepared_metric_queries(queries)
    assert compile_metric.call_count == len(config["metrics"])
    assert [indices for indices, _ in groups] == [(0, 3), (1, 4), (2,)]
    assert sorted(i for indices, _ in groups for i in indices) == list(range(5))
    for indices, plan in groups:
        sql = plan.sql if plan else queries[indices[0]][1]
        assert sql.count("FROM spans AS custom_metric_source FINAL") == 1
        assert "LIMIT " not in sql
        if plan:
            assert plan.metrics == tuple(queries[i][0] for i in indices)
            assert plan.params == queries[indices[0]][2]
    assert "quantilesExact(0.25, 0.5)" in groups[0][1].sql
    assert config == before and builder._latest_state_spans_required is True
    assert builder.build_compatible_metric_group_query(latest_state=True) is None


@pytest.mark.parametrize("difference", ["key", "filter"])
def test_pair_after_outlier_not_only_prefix(difference):
    config = _config(filtered=False, aggregations=("max", "avg", "min"))
    if difference == "key":
        config["metrics"][0]["attribute_key"] = "different_key"
    else:
        config["metrics"][0]["filters"] = [_filter("fixture", ["other"])]
    builder, queries = _prepare_partial_groups(config)
    groups = builder.group_prepared_metric_queries(queries)
    assert [indices for indices, _ in groups] == [(0,), (1, 2)]
    assert groups[0][1] is None and groups[1][1] is not None


@pytest.mark.parametrize(
    "difference",
    ["params", "settings", "tail", "dimensions", "unsupported", "annotation"],
)
def test_compiler_contract_stays_fail_closed(difference):
    builder, queries = _prepare_partial_groups(
        _config(filtered=False, aggregations=("avg", "min"))
    )
    metric, sql, params = queries[1]
    if difference == "params":
        params = {**params, "project_ids": ["33333333-3333-4333-8333-333333333333"]}
    elif difference == "settings":
        sql += ", max_threads=1"
    elif difference == "tail":
        sql = sql.replace("attrs_number", "attrs_bool")
    elif difference == "dimensions":
        sql = sql.replace("toStartOfDay", "toStartOfWeek")
    elif difference == "unsupported":
        metric = dict(metric, type="eval_metric")
    else:
        builder.breakdowns = [{"type": "annotation", "name": "fixture"}]
    groups = builder.group_prepared_metric_queries((queries[0], (metric, sql, params)))
    assert groups == [((0,), None), ((1,), None)]


@pytest.mark.parametrize("worker", [False, True])
def test_actual_public_disjoint_fetches_order_labels_deadline_and_capped_series(
    monkeypatch, worker
):
    config = _partial_group_config()
    original = deepcopy(config)
    builder, queries = _prepare_partial_groups(config)
    groups = builder.group_prepared_metric_queries(queries)
    by_sql = {
        plan.sql if plan else queries[indices[0]][1]: (indices, plan)
        for indices, plan in groups
    }
    fetched, remaining = [], []
    lock = Lock()

    class Deadline:
        def remaining_ms(self, ceiling=None, **kwargs):
            with lock:
                value = 9000 - 100 * len(remaining)
                remaining.append(value)
                return value

    monkeypatch.setattr(view.ReadDeadline, "start", lambda *_: Deadline())

    def fetch(**kwargs):
        with lock:
            fetched.append(kwargs)
        indices, plan = by_sql[kwargs["sql"]]
        if plan is None:
            return []
        return [
            {
                "time_bucket": END.replace(hour=0),
                "breakdown_value": f"series_{series:03}",
                **{
                    column: (None if series == 0 else float(index - 3))
                    for column, index in zip(plan.value_columns, indices, strict=True)
                },
            }
            for series in range(257)
        ]

    response, calls, _ = _execute(config, worker=worker, failure=fetch)
    assert response.status_code == 200 and calls.call_count == 3
    result = response.data["result"]
    assert result["query_complete"] is True
    assert result["query_status"] == "complete"
    assert result["query_exact"] is True
    assert result["query_sampled"] is False
    metrics = result["metrics"]
    assert [metric["id"] for metric in metrics] == [m["id"] for m in config["metrics"]]
    assert [metric["name"] for metric in metrics] == [
        m["display_name"] for m in config["metrics"]
    ]
    assert all(m["query_exact"] for m in metrics)
    for index, metric in enumerate(metrics):
        if index == 2:
            assert all(point["value"] is None for point in metric["series"][0]["data"])
        else:
            assert len(metric["series"]) == settings.DASHBOARD_BREAKDOWN_MAX_SERIES
            assert metric["series_total"] == 257
            assert metric["series_truncated"] is True
            assert {s["name"] for s in metric["series"]} <= {
                f"series_{i:03}" for i in range(257)
            }
            for series in metric["series"]:
                values = [p["value"] for p in series["data"] if p["value"] is not None]
                assert values == (
                    [] if series["name"] == "series_000" else [float(index - 3)]
                )
    assert len({call["sql"] for call in fetched}) == 3
    # A public request first asks the shared wall what it has left, so it can
    # route this read inline or to the background before any statement runs;
    # the exact worker is already that background lane and skips the question.
    # The routing decision only reads the wall, and this fixture is unfiltered,
    # so it embeds no candidate CTE and the cost probe issued no statement of
    # its own. Each read then consumes a fresh shared budget, followed by the
    # collection fence. Formatting a complete exact payload does not start
    # another read and must not trigger a final deadline check that discards
    # those results.
    if worker:
        assert remaining == [9000, 8900, 8800, 8700]
        assert {call["timeout_ms"] for call in fetched} == set(remaining[:3])
    else:
        assert remaining == [9000, 8900, 8800, 8700, 8600]
        assert {call["timeout_ms"] for call in fetched} == set(remaining[1:4])
    assert config == original


@pytest.fixture
def root_final_native(request):
    run, insert = request.getfixturevalue("engine")
    # Per-metric exact reads pack a complete dashboard winner, not just the
    # filter and metric columns. Mirror the remaining stored fields of schema 002.
    run("""ALTER TABLE spans
        ADD COLUMN org_id Nullable(UUID), ADD COLUMN trace_session_id Nullable(UUID),
        ADD COLUMN prompt_version_id Nullable(UUID), ADD COLUMN prompt_label_id Nullable(UUID),
        ADD COLUMN custom_eval_config_id Nullable(UUID),
        ADD COLUMN gen_ai_system LowCardinality(String), ADD COLUMN gen_ai_operation LowCardinality(String),
        ADD COLUMN operation_name LowCardinality(String), ADD COLUMN input_gcs_url Nullable(String),
        ADD COLUMN output_gcs_url Nullable(String), ADD COLUMN tags String DEFAULT '[]',
        ADD COLUMN eval_status LowCardinality(String), ADD COLUMN semconv_source LowCardinality(String),
        ADD COLUMN updated_at DateTime64(6, 'UTC') DEFAULT start_time""")
    return run, insert


@pytest.mark.parametrize(
    "kind,operation,value,per_metric",
    [
        (None, None, None, False),
        ("boolean", "equals", False, False),
        ("boolean", "equals", True, True),
        ("number", "equals", 0, True),
        ("boolean", "not_equals", True, False),
        ("number", "not_equals", 1, False),
        ("text", "not_in", ["one"], True),
        ("text", "not_contains", "one", False),
        ("boolean", "is_null", None, False),
        ("boolean", "is_not_null", None, True),
    ],
)
def test_native_dashboard_fallback_resolves_winners_before_exact_time(
    root_final_native, kind, operation, value, per_metric
):
    run, insert = root_final_native
    start, end = END.replace(minute=15), END.replace(minute=30)
    base = {
        "project_id": PROJECT,
        "start_time": END.replace(minute=20),
        "attrs_bool": {"ready": 0},
        "attrs_number": {"ready": 0},
        "attrs_string": {"ready": "zero"},
        "latency_ms": 90,
    }

    def add(name, **changes):
        insert(**{**base, "id": name, **changes})

    for name, time in (
        ("before", start - timedelta(minutes=5)),
        ("after", end + timedelta(minutes=10)),
    ):
        add(name)
        add(name, _version=2, start_time=time)
    add("clear")
    add(
        "clear",
        _version=2,
        attrs_bool={},
        attrs_number={},
        attrs_string={},
        latency_ms=70,
    )
    add(
        "wrong-type",
        attrs_bool={},
        attrs_number={},
        attrs_string={"ready": "other"},
        latency_ms=20,
    )
    add("child", parent_span_id="parent")
    add("nil-parent", parent_span_id="00000000-0000-0000-0000-000000000000")
    add("root-to-child")
    add("root-to-child", _version=2, parent_span_id="parent")
    add("deleted")
    add("deleted", _version=2, is_deleted=1)
    add("foreign", project_id=WORKSPACE)

    for positive in (False, True):
        if positive:
            add("zero", latency_ms=10, parent_span_id="")
            add(
                "one",
                attrs_bool={"ready": 1},
                attrs_number={"ready": 1},
                attrs_string={"ready": "one"},
                latency_ms=30,
            )
            add("reverse", start_time=start - timedelta(minutes=5))
            add("reverse", _version=2, latency_ms=50)
            add("zero", service_name="other-service", latency_ms=17)
            add("zero", start_time=END + timedelta(hours=1), latency_ms=99)
            add("at-start", start_time=start, latency_ms=19)
            add("at-end", start_time=end, latency_ms=99)
            add("nullable", latency_ms=None)

        # Complete physical winners, materialized before ANY mutable filter.
        winners = run(
            "SELECT project_id,start_time,is_deleted,parent_span_id,"
            "attrs_bool,attrs_number,attrs_string,latency_ms FROM spans FINAL"
        )
        roots = [
            r
            for r in winners
            if r["project_id"] == PROJECT
            and not r["is_deleted"]
            and r["parent_span_id"] in (None, "")
            and start <= r["start_time"].replace(tzinfo=UTC) < end
        ]
        if kind:
            column = {
                "boolean": "attrs_bool",
                "number": "attrs_number",
                "text": "attrs_string",
            }[kind]

            def matches(row, column=column):
                attrs = row[column]
                if operation == "is_null":
                    return "ready" not in attrs
                if "ready" not in attrs:
                    return False
                actual = attrs["ready"]
                return {
                    "equals": lambda: actual == value,
                    "not_equals": lambda: actual != value,
                    "not_in": lambda: actual not in value,
                    "not_contains": lambda: value not in actual,
                    "is_not_null": lambda: True,
                }[operation]()

            roots = [r for r in roots if matches(r)]
        values = [r["latency_ms"] for r in roots if r["latency_ms"] is not None]
        body = _config(filtered=False)
        body.update(
            breakdowns=[],
            time_range={
                "custom_start": start.isoformat(),
                "custom_end": end.isoformat(),
            },
        )
        filters = (
            [
                {
                    "column_id": "ready",
                    "filter_config": {
                        "col_type": "SPAN_ATTRIBUTE",
                        "filter_type": kind,
                        "filter_op": operation,
                        "filter_value": value,
                    },
                }
            ]
            if kind
            else []
        )
        body["filters"] = [] if per_metric else filters
        body["metrics"] = [
            {
                "id": "latency",
                "name": "latency",
                "type": "system_metric",
                "source": "traces",
                "aggregation": "avg",
                "filters": filters if per_metric else [],
            }
        ]
        builder = _builder(body)
        sql, params = builder.build_metric_query(builder.metrics[0])
        assert "parent_span_id" in sql and "avg(latency_ms)" in sql
        actual = run(sql, params)
        assert len(actual) == bool(roots)
        if roots:
            assert values  # This fixture never relies on an all-NULL average.
            assert actual[0]["value"] == sum(values) / len(values)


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
def test_native_dashboard_dotted_metadata_scalars_filter_typed_maps(
    root_final_native, key, kind, operation, value, expected
):
    """TH-11542: ingest-derived ``metadata.<key>`` scalars filter by typed Map."""
    run, insert = root_final_native
    start, end = END.replace(minute=15), END.replace(minute=30)
    # name: (attrs_number, attrs_bool, attrs_string, latency_ms). Missing keys,
    # text-typed values and undotted keys must never match (Map defaults 0/false).
    seeds = {
        "zero": ({"metadata.retry_count": 0}, {}, {}, 10),
        "two": ({"metadata.retry_count": 2}, {"metadata.vip": 1}, {}, 20),
        "three": ({"metadata.retry_count": 3}, {"metadata.vip": 0}, {}, 40),
        "seven": ({"metadata.retry_count": 7}, {"metadata.vip": 1}, {}, 80),
        "missing": ({}, {}, {}, 160),
        "wrong-type": ({}, {}, {"metadata.retry_count": "2", "metadata.vip": "1"}, 320),
        "undotted": ({"retry_count": 1}, {"vip": 1}, {}, 640),
    }
    for name, (numbers, flags, strings, latency) in seeds.items():
        insert(
            project_id=PROJECT,
            id=name,
            start_time=END.replace(minute=20),
            attrs_number=numbers,
            attrs_bool=flags,
            attrs_string=strings,
            latency_ms=latency,
        )
    body = _config(filtered=False)
    body.update(
        breakdowns=[],
        time_range={"custom_start": start.isoformat(), "custom_end": end.isoformat()},
        filters=[
            {
                "column_id": key,
                "filter_config": {
                    "col_type": "SPAN_ATTRIBUTE",
                    "filter_type": kind,
                    "filter_op": operation,
                    "filter_value": value,
                },
            }
        ],
        metrics=[
            {
                "id": "latency",
                "name": "latency",
                "type": "system_metric",
                "source": "traces",
                "aggregation": "avg",
                "filters": [],
            }
        ],
    )
    builder = _builder(body)
    sql, params = builder.build_metric_query(builder.metrics[0])
    typed_map = {"number": "attrs_number", "boolean": "attrs_bool"}[kind]
    symbol = {"greater_than": ">", "less_than": "<", "between": "BETWEEN"}
    tail = r"AND%\((\w+)\)s" if operation == "between" else ""
    match = re.search(
        rf"{typed_map}\[%\((\w+)\)s\]{symbol.get(operation, '=')}%\((\w+)\)s{tail}",
        "".join(sql.split()),
    )
    assert match and params[match[1]] == key
    bounds = [params[name] for name in match.groups()[1:]]
    assert bounds == (value if operation == "between" else [value])
    actual = run(sql, params)
    assert len(actual) == 1
    assert actual[0]["value"] == sum(seeds[n][3] for n in expected) / len(expected)
