"""Trace Explorer primary graph metrics for time_to_first_token and agent_talk_percentage.

Regression tests for TH-16778: selecting Time to First Token or Agent Talk %
must compute and return each metric's own series (or null when absent) instead
of falling back to average latency.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import mock

import pytest

from tracer.services.clickhouse import exact_graph_reads, graph_dispatch
from tracer.services.clickhouse.bounded_graph_reads import BoundedGraphReadError
from tracer.services.clickhouse.query_builders.time_series import TimeSeriesQueryBuilder
from tracer.services.clickhouse.query_builders.voice_call_list import (
    VOICE_CALL_ROOT_FILTER,
)
from tracer.tests import test_graph_native_cost_coverage as graph_fixtures
from tracer.tests.test_graph_native_cost_coverage import (
    END,
    FILTERS,
    PROJECT,
    START,
    USER,
    NativeAnalytics,
)

native_graph_db = graph_fixtures.native_graph_db

_MODEL_FILTER = {
    "column_id": "model",
    "filter_config": {
        "col_type": "SYSTEM_METRIC",
        "filter_type": "text",
        "filter_op": "equals",
        "filter_value": "gpt-4.1",
    },
}


def _insert_span(
    client,
    *,
    span_id: str,
    trace_id: str | None = None,
    parent_span_id: str = "",
    observation_type: str = "llm",
    start: datetime = START,
    latency_ms: int = 417,
    model: str = "gpt-4.1",
    attrs_string: dict[str, str] | None = None,
    attrs_number: dict[str, float] | None = None,
    version: int = 1,
    is_deleted: int = 0,
):
    row = {
        "project_id": PROJECT,
        "end_user_id": USER,
        "trace_id": trace_id or span_id,
        "id": span_id,
        "parent_span_id": parent_span_id,
        "name": span_id,
        "observation_type": observation_type,
        "service_name": "",
        "start_time": start,
        "latency_ms": latency_ms,
        "status": "OK",
        "model": model,
        "cost": 0.01,
        "total_tokens": 10,
        "prompt_tokens": 6,
        "completion_tokens": 4,
        "attrs_string": attrs_string or {},
        "attrs_number": attrs_number or {},
        "_version": version,
        "is_deleted": is_deleted,
    }
    client.execute(
        f"INSERT INTO spans ({', '.join(row)}) VALUES",
        [tuple(row.values())],
    )


# ---------------------------------------------------------------------------
# Unit tests: formatting, dispatch mapping, SQL generation, batch merge
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    ("metric_id", "output_column", "metric_value"),
    [
        ("time_to_first_token", "avg_time_to_first_token", 125.5),
        ("agent_talk_percentage", "avg_agent_talk_percentage", 66.67),
    ],
)
def test_format_system_metric_graph_returns_own_series_not_latency(
    metric_id, output_column, metric_value
):
    builder = TimeSeriesQueryBuilder(
        project_id=PROJECT,
        filters=FILTERS,
        interval="hour",
        start_date=START,
        end_date=END,
        metric_id=metric_id,
    )
    rows = [
        {
            "time_bucket": START,
            "avg_latency": 417.75862069,
            "total_tokens": 60,
            "avg_cost": 0.02,
            "traffic_count": 6,
            "prompt_tokens": 30,
            "completion_tokens": 30,
            "error_rate": 0.0,
            output_column: metric_value,
        },
        {
            "time_bucket": START + timedelta(hours=1),
            "avg_latency": 2340.142857143,
            "total_tokens": 40,
            "avg_cost": 0.01,
            "traffic_count": 4,
            "prompt_tokens": 20,
            "completion_tokens": 20,
            "error_rate": 0.0,
            output_column: None,
        },
    ]
    columns = list(rows[0].keys())

    metrics = builder.format_result(rows, columns, gaps=True)
    formatted = graph_dispatch.format_system_metric_graph(metrics, metric_id)

    assert formatted["metric_name"] == metric_id
    assert [point["value"] for point in formatted["data"]] == [metric_value, None]
    assert [point["primary_traffic"] for point in formatted["data"]] == [6, 4]


@pytest.mark.unit
@pytest.mark.parametrize("gaps", [False, True])
@pytest.mark.parametrize(
    ("metric_id", "output_column"),
    [
        ("time_to_first_token", "avg_time_to_first_token"),
        ("agent_talk_percentage", "avg_agent_talk_percentage"),
    ],
)
def test_format_result_preserves_none_vs_real_zero_for_dict_and_tuple_rows(
    gaps, metric_id, output_column
):
    builder = TimeSeriesQueryBuilder(
        project_id=PROJECT,
        filters=FILTERS,
        interval="hour",
        start_date=START,
        end_date=END + timedelta(hours=1),
        metric_id=metric_id,
    )
    columns = [
        "time_bucket",
        "avg_latency",
        "total_tokens",
        "avg_cost",
        "traffic_count",
        "prompt_tokens",
        "completion_tokens",
        "error_rate",
        output_column,
    ]
    dict_rows = [
        {
            "time_bucket": START,
            "avg_latency": 417.76,
            "total_tokens": 10,
            "avg_cost": 0.01,
            "traffic_count": 3,
            "prompt_tokens": 5,
            "completion_tokens": 5,
            "error_rate": 0.0,
            output_column: None,
        },
        {
            "time_bucket": START + timedelta(hours=1),
            "avg_latency": 500.0,
            "total_tokens": 10,
            "avg_cost": 0.01,
            "traffic_count": 1,
            "prompt_tokens": 5,
            "completion_tokens": 5,
            "error_rate": 0.0,
            output_column: 0.0,
        },
    ]
    tuple_rows = [tuple(row[col] for col in columns) for row in dict_rows]

    for rows in (dict_rows, tuple_rows):
        metrics = builder.format_result(rows, columns, gaps=gaps)
        values = [point["value"] for point in metrics[metric_id]]
        # Hour 0: traffic exists, metric absent -> None (never 0, never latency).
        # Hour 1: real zero measurement -> 0.0 (never None).
        # Hour 2: empty bucket -> None.
        assert values == [None, 0.0, None]


@pytest.mark.unit
@pytest.mark.parametrize(
    "metric_id",
    [None, "latency", "cost", "tokens", "traffic", "error_rate"],
)
def test_standard_metrics_never_project_attrs_number_for_derived_metrics(metric_id):
    builder = TimeSeriesQueryBuilder(
        project_id=PROJECT,
        filters=FILTERS,
        interval="hour",
        exact_snapshot=True,
        observe_type="trace",
        start_date=START,
        end_date=END,
        metric_id=metric_id,
    )
    sql, _ = builder.build()

    assert "attrs_number" not in sql
    assert "gen_ai.server.time_to_first_token" not in sql
    assert "call.talk_ratio" not in sql
    assert "avg_time_to_first_token" not in sql
    assert "avg_agent_talk_percentage" not in sql


@pytest.mark.unit
@pytest.mark.parametrize("observe_type", ["trace", "span"])
@pytest.mark.parametrize("filtered", [False, True])
@pytest.mark.parametrize(
    ("metric_id", "output_column", "expected_tokens"),
    [
        (
            "time_to_first_token",
            "avg_time_to_first_token",
            (
                "mapContains(attrs_number, 'gen_ai.server.time_to_first_token')",
                "attrs_string['traceai.timing.server_ttft.unit'] = 's'",
                "isFinite(",
            ),
        ),
        (
            "agent_talk_percentage",
            "avg_agent_talk_percentage",
            (
                "parent_span_id IS NULL OR parent_span_id = ''",
                "observation_type = 'conversation'",
                "mapContains(attrs_number, 'call.talk_ratio')",
                "isFinite(",
            ),
        ),
    ],
)
def test_exact_raw_query_emits_derived_metric_expression_and_keeps_compact_suffix(
    observe_type, filtered, metric_id, output_column, expected_tokens
):
    filters = [*FILTERS, _MODEL_FILTER] if filtered else list(FILTERS)
    builder = TimeSeriesQueryBuilder(
        project_id=PROJECT,
        filters=filters,
        interval="hour",
        exact_snapshot=True,
        resolve_span_versions=True,
        observe_type=observe_type,
        start_date=START,
        end_date=END,
        metric_id=metric_id,
    )
    sql, _ = builder.build()

    assert f"AS {output_column}" in sql
    for token in expected_tokens:
        assert token in sql
    assert "WHERE tupleElement(graph_latest_row, 8) = 0" in sql
    compact_suffix = sql.split(") AS graph_physical_versions", 1)[1]
    assert "attrs_number" not in compact_suffix
    assert "attrs_string" not in compact_suffix


@pytest.mark.unit
@pytest.mark.parametrize(
    ("metric_id", "output_column"),
    [
        ("time_to_first_token", "avg_time_to_first_token"),
        ("agent_talk_percentage", "avg_agent_talk_percentage"),
    ],
)
def test_fetch_system_metric_graph_fails_closed_when_derived_column_missing(
    monkeypatch, metric_id, output_column
):
    monkeypatch.setattr(
        graph_dispatch, "_read_or_refresh_exact_graph", lambda **_: None
    )
    monkeypatch.setattr(graph_dispatch, "estimate_raw_graph_scan_rows", lambda **_: 100)
    analytics = SimpleNamespace(
        supports_per_query_read_settings=True,
        execute_ch_query=mock.Mock(
            return_value=SimpleNamespace(
                data=[
                    {
                        "time_bucket": START,
                        "avg_latency": 417.76,
                        "total_tokens": 10,
                        "avg_cost": 0.01,
                        "traffic_count": 6,
                        "prompt_tokens": 5,
                        "completion_tokens": 5,
                        "error_rate": 0.0,
                    }
                ],
                columns=sorted(graph_dispatch._TRACE_ROLLUP_RESULT_COLUMNS),
            )
        ),
    )

    assert output_column not in analytics.execute_ch_query.return_value.columns
    with pytest.raises(BoundedGraphReadError, match="query_failed"):
        graph_dispatch.fetch_system_metric_graph_ch(
            analytics=analytics,
            project_id=PROJECT,
            filters=list(FILTERS),
            interval="hour",
            metric_id=metric_id,
            observe_type="trace",
        )


@pytest.mark.unit
def test_merge_exact_trace_contribution_rows_computes_weighted_derived_averages():
    bucket_a = START
    bucket_b = START + timedelta(hours=1)
    bucket_c = START + timedelta(hours=2)
    base_columns = [
        "time_bucket",
        "latency_sum",
        "total_tokens",
        "cost_sum",
        "traffic_count",
        "prompt_tokens",
        "completion_tokens",
        "error_count",
        "time_to_first_token_sum",
        "time_to_first_token_count",
    ]
    rows, columns = exact_graph_reads._merge_exact_trace_contribution_rows(
        [
            (
                [
                    {
                        "time_bucket": bucket_a,
                        "latency_sum": 1000,
                        "total_tokens": 10,
                        "cost_sum": 0.01,
                        "traffic_count": 2,
                        "prompt_tokens": 5,
                        "completion_tokens": 5,
                        "error_count": 0,
                        "time_to_first_token_sum": 200.0,
                        "time_to_first_token_count": 1,
                    },
                    {
                        "time_bucket": bucket_b,
                        "latency_sum": 500,
                        "total_tokens": 5,
                        "cost_sum": 0.01,
                        "traffic_count": 1,
                        "prompt_tokens": 3,
                        "completion_tokens": 2,
                        "error_count": 0,
                        "time_to_first_token_sum": 0.0,
                        "time_to_first_token_count": 0,
                    },
                ],
                base_columns,
            ),
            (
                [
                    {
                        "time_bucket": bucket_a,
                        "latency_sum": 3000,
                        "total_tokens": 20,
                        "cost_sum": 0.02,
                        "traffic_count": 3,
                        "prompt_tokens": 10,
                        "completion_tokens": 10,
                        "error_count": 0,
                        "time_to_first_token_sum": 1000.0,
                        "time_to_first_token_count": 2,
                    },
                    {
                        "time_bucket": bucket_c,
                        "latency_sum": 600,
                        "total_tokens": 5,
                        "cost_sum": 0.01,
                        "traffic_count": 1,
                        "prompt_tokens": 3,
                        "completion_tokens": 2,
                        "error_count": 0,
                        "time_to_first_token_sum": 0.0,
                        "time_to_first_token_count": 1,
                    },
                ],
                base_columns,
            ),
        ]
    )

    assert "avg_time_to_first_token" in columns
    by_bucket = {row["time_bucket"]: row["avg_time_to_first_token"] for row in rows}
    # Weighted mean (200 + 1000) / (1 + 2) = 400.0, NOT unweighted (200 + 500) / 2.
    assert by_bucket[bucket_a] == pytest.approx(400.0)
    assert by_bucket[bucket_b] is None
    assert by_bucket[bucket_c] == 0.0


# ---------------------------------------------------------------------------
# Integration tests against real ClickHouse 25.3
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.parametrize("observe_type", ["trace", "span"])
@pytest.mark.parametrize("filtered", [False, True])
def test_ch25_non_streaming_non_voice_project_returns_null_not_latency(
    native_graph_db, monkeypatch, observe_type, filtered
):
    """Exact TH-16778 repro: spans without TTFT or voice talk_ratio return null."""
    client = native_graph_db
    for index in range(3):
        _insert_span(
            client,
            span_id=f"root-{index}",
            trace_id=f"trace-{index}",
            observation_type="agent",
            latency_ms=418,
            start=START + timedelta(minutes=index),
        )
    analytics = NativeAnalytics(client)
    monkeypatch.setattr(
        graph_dispatch, "_read_or_refresh_exact_graph", lambda **_: None
    )
    monkeypatch.setattr(
        graph_dispatch, "_affordable_raw_graph_seed", lambda **_: (None, 0)
    )
    filters = [*FILTERS, _MODEL_FILTER] if filtered else list(FILTERS)

    latency = graph_dispatch.fetch_system_metric_graph_ch(
        analytics=analytics,
        project_id=PROJECT,
        filters=filters,
        interval="hour",
        metric_id="latency",
        observe_type=observe_type,
    )
    ttft = graph_dispatch.fetch_system_metric_graph_ch(
        analytics=analytics,
        project_id=PROJECT,
        filters=filters,
        interval="hour",
        metric_id="time_to_first_token",
        observe_type=observe_type,
    )
    talk = graph_dispatch.fetch_system_metric_graph_ch(
        analytics=analytics,
        project_id=PROJECT,
        filters=filters,
        interval="hour",
        metric_id="agent_talk_percentage",
        observe_type=observe_type,
    )

    assert latency["data"][0]["value"] == pytest.approx(418.0)
    assert ttft["data"][0]["value"] is None
    assert ttft["data"][0]["primary_traffic"] == 3
    assert ttft["metric_statistic"] == "mean"
    assert talk["data"][0]["value"] is None
    assert talk["data"][0]["primary_traffic"] == 3
    assert talk["metric_statistic"] == "mean"


@pytest.mark.integration
@pytest.mark.parametrize("observe_type", ["trace", "span"])
@pytest.mark.parametrize("filtered", [False, True])
def test_ch25_time_to_first_token_computes_ms_and_seconds_and_skips_absent(
    native_graph_db, monkeypatch, observe_type, filtered
):
    client = native_graph_db
    # Hour 0: root without TTFT (1000ms), ms-TTFT child (400ms), seconds-TTFT
    # child (0.2s = 200ms), and NaN TTFT child (ignored). Mean TTFT = 300ms.
    _insert_span(
        client,
        span_id="root-0",
        trace_id="trace-0",
        observation_type="agent",
        latency_ms=1000,
    )
    _insert_span(
        client,
        span_id="llm-ms",
        trace_id="trace-0",
        parent_span_id="root-0",
        observation_type="llm",
        latency_ms=800,
        attrs_number={"gen_ai.server.time_to_first_token": 400.0},
    )
    _insert_span(
        client,
        span_id="llm-sec",
        trace_id="trace-0",
        parent_span_id="root-0",
        observation_type="llm",
        latency_ms=600,
        attrs_number={"gen_ai.server.time_to_first_token": 0.2},
        attrs_string={"traceai.timing.server_ttft.unit": "s"},
    )
    _insert_span(
        client,
        span_id="llm-nan",
        trace_id="trace-0",
        parent_span_id="root-0",
        observation_type="llm",
        latency_ms=400,
        attrs_number={"gen_ai.server.time_to_first_token": float("nan")},
    )
    # Hour 1: valid 0.0ms TTFT must stay 0.0 (not None).
    _insert_span(
        client,
        span_id="llm-zero",
        trace_id="trace-1",
        observation_type="llm",
        start=START + timedelta(hours=1),
        latency_ms=900,
        attrs_number={"gen_ai.server.time_to_first_token": 0.0},
    )

    analytics = NativeAnalytics(client)
    monkeypatch.setattr(
        graph_dispatch, "_read_or_refresh_exact_graph", lambda **_: None
    )
    monkeypatch.setattr(
        graph_dispatch, "_affordable_raw_graph_seed", lambda **_: (None, 0)
    )
    filters = [*FILTERS, _MODEL_FILTER] if filtered else list(FILTERS)

    response = graph_dispatch.fetch_system_metric_graph_ch(
        analytics=analytics,
        project_id=PROJECT,
        filters=filters,
        interval="hour",
        metric_id="time_to_first_token",
        observe_type=observe_type,
    )

    assert response["query_status"] == "complete"
    assert response["data"][0]["value"] == pytest.approx(300.0)
    assert response["data"][1]["value"] == 0.0

    # Also verify exact-snapshot reader on unfiltered and filtered span partition.
    if not filtered:
        exact = exact_graph_reads.read_exact_system_graph(
            analytics=analytics,
            project_id=PROJECT,
            filters=list(FILTERS),
            interval="hour",
            metric_id="time_to_first_token",
            observe_type=observe_type,
        )
        assert exact["data"][0]["value"] == pytest.approx(300.0)
        assert exact["data"][1]["value"] == 0.0
    elif observe_type == "span":
        exact_span = exact_graph_reads.read_exact_system_graph(
            analytics=analytics,
            project_id=PROJECT,
            filters=filters,
            interval="hour",
            metric_id="time_to_first_token",
            observe_type="span",
        )
        assert exact_span["data"][0]["value"] == pytest.approx(300.0)
        assert exact_span["data"][1]["value"] == 0.0
    else:
        batch_builder = TimeSeriesQueryBuilder(
            project_id=PROJECT,
            filters=filters,
            interval="hour",
            exact_snapshot=True,
            observe_type="trace",
            start_date=START,
            end_date=END,
            metric_id="time_to_first_token",
        )
        batch_sql, batch_params = batch_builder.build_exact_trace_contribution_batch(
            ["trace-0", "trace-1"]
        )
        batch_result = analytics.execute_ch_query(batch_sql, batch_params)
        merged_rows, merged_columns = (
            exact_graph_reads._merge_exact_trace_contribution_rows(
                [(batch_result.data, batch_result.columns)]
            )
        )
        formatted_batch = batch_builder.format_result(
            merged_rows, merged_columns, gaps=True
        )
        assert formatted_batch["time_to_first_token"][0]["value"] == pytest.approx(
            300.0
        )
        assert formatted_batch["time_to_first_token"][1]["value"] == 0.0


@pytest.mark.integration
@pytest.mark.parametrize("observe_type", ["trace", "span"])
@pytest.mark.parametrize("filtered", [False, True])
def test_ch25_agent_talk_percentage_uses_canonical_conversation_roots(
    native_graph_db, monkeypatch, observe_type, filtered
):
    client = native_graph_db
    # Hour 0:
    # - voice root 1: talk_ratio=2.0 -> round(2/3*100, 2) = 66.67
    # - child llm on voice root 1 with talk_ratio=9.0 -> ignored (not root conversation)
    # - voice root 2: talk_ratio=0.0 -> 0.0
    # - voice root 3: no talk_ratio -> ignored (does not dilute denominator)
    # - child conversation span with talk_ratio=3.0 -> ignored (not root)
    # - voice root 4: negative talk_ratio=-1.0 -> ignored
    # Expected Hour 0 mean: (66.67 + 0.0) / 2 = 33.335
    _insert_span(
        client,
        span_id="voice-1",
        trace_id="call-1",
        observation_type="conversation",
        latency_ms=60_000,
        attrs_number={"call.talk_ratio": 2.0},
    )
    _insert_span(
        client,
        span_id="voice-1-llm",
        trace_id="call-1",
        parent_span_id="voice-1",
        observation_type="llm",
        latency_ms=800,
        attrs_number={"call.talk_ratio": 9.0},
    )
    _insert_span(
        client,
        span_id="voice-2",
        trace_id="call-2",
        observation_type="conversation",
        latency_ms=30_000,
        attrs_number={"call.talk_ratio": 0.0},
    )
    _insert_span(
        client,
        span_id="voice-3-no-ratio",
        trace_id="call-3",
        observation_type="conversation",
        latency_ms=20_000,
    )
    _insert_span(
        client,
        span_id="chain-root",
        trace_id="non-call",
        observation_type="chain",
        latency_ms=500,
    )
    _insert_span(
        client,
        span_id="child-conv",
        trace_id="non-call",
        parent_span_id="chain-root",
        observation_type="conversation",
        latency_ms=400,
        attrs_number={"call.talk_ratio": 3.0},
    )
    _insert_span(
        client,
        span_id="voice-neg",
        trace_id="call-neg",
        observation_type="conversation",
        latency_ms=10_000,
        attrs_number={"call.talk_ratio": -1.0},
    )
    # Hour 1: non-voice span only -> None (not 0.0, not latency 5000).
    _insert_span(
        client,
        span_id="plain-llm",
        trace_id="plain-trace",
        observation_type="llm",
        start=START + timedelta(hours=1),
        latency_ms=5_000,
    )

    analytics = NativeAnalytics(client)
    monkeypatch.setattr(
        graph_dispatch, "_read_or_refresh_exact_graph", lambda **_: None
    )
    monkeypatch.setattr(
        graph_dispatch, "_affordable_raw_graph_seed", lambda **_: (None, 0)
    )
    filters = [*FILTERS, _MODEL_FILTER] if filtered else list(FILTERS)

    response = graph_dispatch.fetch_system_metric_graph_ch(
        analytics=analytics,
        project_id=PROJECT,
        filters=filters,
        interval="hour",
        metric_id="agent_talk_percentage",
        observe_type=observe_type,
    )

    assert response["query_status"] == "complete"
    assert response["data"][0]["value"] == pytest.approx(33.335)
    assert response["data"][1]["value"] is None


@pytest.mark.integration
def test_ch25_voice_root_contribution_takes_latest_repolled_version_even_when_cleared(
    native_graph_db, monkeypatch
):
    client = native_graph_db
    client.execute("SYSTEM STOP MERGES spans")
    try:
        # Call 1 updated from 50% (ratio=1.0) to 75% (ratio=3.0) on repoll.
        _insert_span(
            client,
            span_id="call-1-root",
            trace_id="call-1",
            observation_type="conversation",
            latency_ms=20_000,
            attrs_number={"call.talk_ratio": 1.0},
            version=1,
        )
        _insert_span(
            client,
            span_id="call-1-root",
            trace_id="call-1",
            observation_type="conversation",
            latency_ms=40_000,
            attrs_number={"call.talk_ratio": 3.0},
            version=2,
        )
        # Call 2 cleared talk_ratio on repoll: v2 NULL must override v1 50%.
        _insert_span(
            client,
            span_id="call-2-root",
            trace_id="call-2",
            observation_type="conversation",
            latency_ms=20_000,
            attrs_number={"call.talk_ratio": 1.0},
            version=1,
        )
        _insert_span(
            client,
            span_id="call-2-root",
            trace_id="call-2",
            observation_type="conversation",
            latency_ms=25_000,
            attrs_number={},
            version=2,
        )

        analytics = NativeAnalytics(client)
        monkeypatch.setattr(
            graph_dispatch, "_read_or_refresh_exact_graph", lambda **_: None
        )
        monkeypatch.setattr(
            graph_dispatch, "_affordable_raw_graph_seed", lambda **_: (None, 0)
        )

        response = graph_dispatch.fetch_system_metric_graph_ch(
            analytics=analytics,
            project_id=PROJECT,
            filters=[*FILTERS, VOICE_CALL_ROOT_FILTER],
            interval="hour",
            metric_id="agent_talk_percentage",
            observe_type="trace",
        )

        assert response["query_status"] == "complete"
        # Call 1 contributes 75.0; Call 2 latest version is NULL (excluded).
        assert response["data"][0]["value"] == pytest.approx(75.0)
        assert response["data"][0]["primary_traffic"] == 2
    finally:
        client.execute("SYSTEM START MERGES spans")
