"""Pass/fail graph buckets against the real ClickHouse test sidecar."""

from datetime import UTC, datetime, timedelta

import pytest

from conftest import (
    _ch_test_native_client,
    _ch_test_owned_database,
    _open_ch_test_http_client,
)
from tracer.models.observation_span import EvalLogger
from tracer.services.clickhouse.graph_dispatch import fetch_eval_graph_ch
from tracer.services.clickhouse.v2.query_builders.eval_metrics import (
    EvalMetricsQueryBuilderV2,
)
from tracer.tests._ch_seed import _ensure_ch_eval_logger_table, seed_ch_eval_loggers
from tracer.tests.test_graph_native_cost_coverage import NativeAnalytics

pytestmark = pytest.mark.integration

START = datetime(2026, 10, 20, 12, tzinfo=UTC)
END = START + timedelta(hours=3, minutes=-1)


@pytest.fixture
def eval_store(settings, custom_eval_config):
    settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger"
    with _ch_test_owned_database("test_eval_pass_rate_") as database:
        http = _open_ch_test_http_client(database=database)
        try:
            _ensure_ch_eval_logger_table(http)

            def seed(verdicts, *, hour=0, **lifecycle):
                created_at = START + timedelta(hours=hour, minutes=5)
                seed_ch_eval_loggers(
                    [
                        EvalLogger(
                            custom_eval_config=custom_eval_config,
                            output_bool=verdict,
                            created_at=created_at,
                            **lifecycle,
                        )
                        for verdict in verdicts
                    ],
                    client=http,
                )

            with _ch_test_native_client(database=database) as native:
                yield seed, NativeAnalytics(native)
        finally:
            http.close()


def _builder(config, *, eval_output_type="PASS_FAIL", choices=None):
    return EvalMetricsQueryBuilderV2(
        project_id=str(config.project_id),
        custom_eval_config_id=str(config.id),
        eval_name=config.name,
        start_date=START,
        end_date=END,
        interval="hour",
        eval_output_type=eval_output_type,
        choices=choices,
    )


def _execute(builder, analytics):
    query, params = builder.build()
    return analytics.execute_ch_query(query, params)


def _fetch_graph(config, analytics, **selection):
    return fetch_eval_graph_ch(
        analytics=analytics,
        project_id=str(config.project_id),
        filters=[
            {
                "column_id": "start_time",
                "filter_config": {
                    "col_type": "SYSTEM_METRIC",
                    "filter_type": "datetime",
                    "filter_op": "between",
                    "filter_value": [START, END],
                },
            }
        ],
        interval="hour",
        req_data_config={
            "id": str(config.id),
            "eval_output_type": "PASS_FAIL",
            **selection,
        },
    )


def _bucket(hour):
    return (START + timedelta(hours=hour)).isoformat()


def test_mixed_verdicts_exclude_unresolved_only_from_pass_rate(
    eval_store, custom_eval_config
):
    seed, analytics = eval_store
    seed([True, True, True, False, None, None])
    result = _execute(_builder(custom_eval_config), analytics)

    assert len(result.data) == 1
    assert result.data[0]["value"] == 75.0
    assert result.data[0]["primary_traffic"] == 6


def test_all_null_bucket_has_traffic_but_no_pass_rate(eval_store, custom_eval_config):
    seed, analytics = eval_store
    seed([None, None])
    result = _execute(_builder(custom_eval_config), analytics)

    assert len(result.data) == 1
    assert result.data[0]["value"] is None
    assert result.data[0]["primary_traffic"] == 2
    graph = _fetch_graph(custom_eval_config, analytics)
    assert graph["query_complete"] is True
    assert graph["data"][0]["value"] is None
    assert graph["data"][0]["primary_traffic"] == 2


def test_error_placeholders_are_not_failed_verdicts(eval_store, custom_eval_config):
    seed, analytics = eval_store
    seed([True, True, True, False])
    seed([False, False], error=True, output_str="ERROR")
    seed([False], hour=1, error=True)
    seed([False], hour=1, output_str="ERROR")
    seed([False], hour=2)

    assert _fetch_graph(custom_eval_config, analytics)["data"] == [
        {"timestamp": _bucket(0), "value": 75.0, "primary_traffic": 6},
        {"timestamp": _bucket(1), "value": None, "primary_traffic": 2},
        {"timestamp": _bucket(2), "value": 0.0, "primary_traffic": 1},
    ]


@pytest.mark.parametrize("status", ["pending", "running", "skipped", "errored"])
def test_unresolved_status_counts_only_toward_traffic(
    eval_store, custom_eval_config, status
):
    seed, analytics = eval_store
    seed([True, False], status=status)

    point = _fetch_graph(custom_eval_config, analytics)["data"][0]
    assert point == {"timestamp": _bucket(0), "value": None, "primary_traffic": 2}


def test_choice_percentages_count_completed_results_only(
    eval_store, custom_eval_config
):
    seed, analytics = eval_store
    seed([None, None, None], output_str="good")
    seed([None], output_str="bad")
    for status in ("pending", "running", "skipped", "errored"):
        seed([None], status=status)
    # A re-run entry can still carry the choice of its previous result.
    seed([None], output_str="good", status="pending")
    seed([None], error=True, output_str="ERROR")
    seed([None], hour=1, status="running")

    query, params = _builder(
        custom_eval_config, eval_output_type="CHOICES", choices=["good", "bad"]
    ).build()
    rows = analytics.execute_ch_query(query, params).data

    points = [(row["total_count"], row["choice_0"], row["choice_1"]) for row in rows]
    assert points == [(10, 75.0, 25.0), (1, None, None)]


def test_no_rows_returns_null_gaps_instead_of_zero(eval_store, custom_eval_config):
    _, analytics = eval_store
    builder = _builder(custom_eval_config)
    result = _execute(builder, analytics)

    assert result.data == []
    expected = {
        "id": str(custom_eval_config.id),
        "name": custom_eval_config.name,
        "data": [{"timestamp": _bucket(hour), "value": None} for hour in range(3)],
    }
    assert builder.format_result(result.data, result.columns) == expected
    assert builder.format_result([], []) == expected


def test_public_graph_read_keeps_mixed_unresolved_and_missing_buckets_distinct(
    eval_store, custom_eval_config
):
    seed, analytics = eval_store
    seed([True, True, True, False, None, None])
    seed([None, None], hour=1)

    graph = _fetch_graph(custom_eval_config, analytics)

    assert graph["query_complete"] is True
    assert graph["data"] == [
        {"timestamp": _bucket(0), "value": 75.0, "primary_traffic": 6},
        {"timestamp": _bucket(1), "value": None, "primary_traffic": 2},
        {"timestamp": _bucket(2), "value": None, "primary_traffic": 0},
    ]


@pytest.mark.parametrize(
    ("selection", "rate"),
    [
        ({}, 80.0),
        ({"value": True}, 80.0),
        ({"value": False}, 20.0),
        ({"value": "Failed"}, 20.0),
    ],
)
def test_public_graph_read_plots_the_rate_of_the_selected_verdict(
    eval_store, custom_eval_config, selection, rate
):
    seed, analytics = eval_store
    seed([True] * 8 + [False] * 2 + [None])
    seed([None], hour=1)

    graph = _fetch_graph(custom_eval_config, analytics, **selection)

    assert graph["query_complete"] is True
    assert graph["data"] == [
        {"timestamp": _bucket(0), "value": rate, "primary_traffic": 11},
        {"timestamp": _bucket(1), "value": None, "primary_traffic": 1},
        {"timestamp": _bucket(2), "value": None, "primary_traffic": 0},
    ]
