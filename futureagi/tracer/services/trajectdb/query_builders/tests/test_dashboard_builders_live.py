"""Live WS-CH-05 contract tests against TrajectDB v1.14.2.

The test owns an isolated node on port 14431 when one is not already running.
It seeds a pair of spans plus score and dimension rows, then executes every
WS-CH-05 builder through the real HTTP client.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import time
import urllib.request
from pathlib import Path

import pytest

from tracer.services.trajectdb.apply_schema import SchemaApplier, TrajectDBHTTP
from tracer.services.trajectdb.client import TrajectDbClient
from tracer.services.trajectdb.query_builders import (
    AgentGraphQueryBuilder, AnnotationGraphQueryBuilder, DashboardQueryBuilder,
    DatasetQueryBuilder, ErrorAnalysisQueryBuilder, EvalMetricsQueryBuilder,
    MonitorMetricsQueryBuilder, SessionTimeSeriesQueryBuilder, SimulationQueryBuilder,
    TimeSeriesQueryBuilder, UserTimeSeriesQueryBuilder,
)

ROOT = Path(__file__).parents[2]
PORT = 14431
URL = os.environ.get("TRAJECTDB_TEST_URL", f"http://127.0.0.1:{PORT}")
PROJECT = f"ws_ch05_{os.getpid()}"
START = "2023-11-14T00:00:00Z"
END = "2023-11-15T00:00:00Z"
FILTERS = [{"column_id": "start_time", "filter_config": {"filter_op": "between", "filter_value": [START, END]}}]


def _ready() -> bool:
    try:
        req = urllib.request.Request(URL + "/", data=b"SELECT 1 FORMAT JSONCompact", method="POST")
        with urllib.request.urlopen(req, timeout=0.5) as response:
            return response.status == 200
    except Exception:
        return False


def _apply_schema(client: TrajectDbClient) -> None:
    SchemaApplier(TrajectDBHTTP(URL)).apply()


@pytest.fixture(scope="module")
def live_client(tmp_path_factory):
    process = None
    if not _ready():
        binary = (
            os.environ.get("TRAJECTDB_BINARY")
            or os.environ.get("TRAJECTDB_TEST_BINARY")
            or shutil.which("trajectdb")
            or ""
        )
        if not binary:
            pytest.skip("no trajectdb binary: set TRAJECTDB_TEST_BINARY")
        data = Path("/tmp/fagi-tdb-ch05-test")
        data.mkdir(parents=True, exist_ok=True)
        process = subprocess.Popen(
            [binary, "serve", "--data", str(data), "--bind", f"127.0.0.1:{PORT}", "--health-bind", f"127.0.0.1:{PORT + 1}", "--max-query-memory-mb", "512", "--allow-insecure-bind"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env={**os.environ, "TRAJECTDB_AUTO_COST_ESTIMATION": "false"},
        )
        for _ in range(100):
            if _ready():
                break
            time.sleep(0.1)
        else:
            process.kill()
            pytest.skip("TrajectDB v1.14.2 did not become ready")
    client = TrajectDbClient(URL, timeout_seconds=15)
    _apply_schema(client)
    client.insert_rows("spans", [
        {"trace_id": "ch05-trace", "span_id": "ch05-root", "project_id": PROJECT, "parent_span_id": "", "name": "root", "kind": "conversation", "status": "OK", "start_ns": 1700000000000000000, "end_ns": 1700000001000000000, "duration_ms": 1000.0, "cost_usd": 1.25, "input_tokens": 2, "output_tokens": 3, "total_tokens": 5, "session_id": "ch05-session", "user_id": "ch05-user", "tags": ["Prod"], "attributes": {"region": "us"}},
        {"trace_id": "ch05-trace", "span_id": "ch05-child", "project_id": PROJECT, "parent_span_id": "ch05-root", "name": "llm", "kind": "llm", "status": "ERROR", "start_ns": 1700000000100000000, "end_ns": 1700000000900000000, "duration_ms": 800.0, "cost_usd": 0.5, "input_tokens": 4, "output_tokens": 6, "total_tokens": 10, "session_id": "ch05-session", "user_id": "ch05-user", "tags": ["Prod"], "attributes": {"region": "us"}},
    ], idempotency_key="ws-ch05-spans", check_columns=False)
    client.insert_rows("pg_tracer_eval_logger", [{"id": "ch05-eval", "_peerdb_version": 1, "custom_eval_config_id": "quality", "trace_id": "ch05-trace", "observation_span_id": "ch05-root", "target_type": "span", "output_float": 0.8, "status": "completed", "error": False, "deleted": False, "created_at": "2023-11-14 22:13:21+00", "updated_at": "2023-11-14 22:13:21+00"}], idempotency_key="ws-ch05-evals")
    try:
        yield client
    finally:
        client.close()
        if process is not None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
        # The requested test data is disposable and must never survive the test.
        subprocess.run(["rm", "-rf", "/tmp/fagi-tdb-ch05-test"], check=False)


@pytest.mark.live
def test_every_dashboard_builder_executes_and_aggregates(live_client: TrajectDbClient):
    builders = [
        TimeSeriesQueryBuilder(PROJECT, FILTERS), SessionTimeSeriesQueryBuilder(PROJECT, FILTERS),
        UserTimeSeriesQueryBuilder(PROJECT, FILTERS), AgentGraphQueryBuilder(PROJECT, FILTERS),
        AnnotationGraphQueryBuilder(PROJECT, filters=FILTERS), ErrorAnalysisQueryBuilder(PROJECT, FILTERS),
    ]
    for builder in builders:
        sql, params = builder.build()
        assert not any(token in sql.upper() for token in ("GROUPING SETS", "FINAL", "EXPLAIN ESTIMATE", "SETTINGS"))
        result = live_client.query(sql, params)
        assert result.row_count >= 0
    series = live_client.query(*TimeSeriesQueryBuilder(PROJECT, FILTERS).build()).as_dicts()[0]
    assert series["traffic_count"] == 2
    assert series["trace_count"] == 1
    assert series["total_tokens"] == 15
    assert float(series["total_cost"]) == pytest.approx(1.75)


@pytest.mark.live
def test_dashboard_eval_monitor_dataset_simulation_sql_is_live(live_client: TrajectDbClient):
    config = {"project_ids": [PROJECT], "time_range": {"custom_start": START, "custom_end": END}, "metrics": [{"id": "span_count"}, {"id": "cost", "aggregation": "sum"}, {"id": "error_rate"}]}
    builders = [DashboardQueryBuilder(config), EvalMetricsQueryBuilder("quality", PROJECT, start_date=__import__("datetime").datetime(2023, 11, 14, tzinfo=__import__("datetime").UTC), end_date=__import__("datetime").datetime(2023, 11, 15, tzinfo=__import__("datetime").UTC)), MonitorMetricsQueryBuilder(PROJECT)]
    builders += [DatasetQueryBuilder({"organization_id": "org", "dataset_id": "missing", "metrics": [{"id": "cell_count"}]}), SimulationQueryBuilder({"organization_id": "org", "metrics": [{"id": "call_count"}]})]
    for builder in builders:
        queries = builder.build_all_queries() if hasattr(builder, "build_all_queries") and not isinstance(builder, MonitorMetricsQueryBuilder) else []
        if isinstance(builder, MonitorMetricsQueryBuilder):
            queries = [builder.build_metric_value_query("COUNT_OF_ERRORS", __import__("datetime").datetime(2023, 11, 14, tzinfo=__import__("datetime").UTC), __import__("datetime").datetime(2023, 11, 15, tzinfo=__import__("datetime").UTC))]
        for sql, params, *_ in queries:
            assert not any(token in sql.upper() for token in ("GROUPING SETS", "FINAL", "EXPLAIN ESTIMATE", "SETTINGS", "DICTGET"))
            live_client.query(sql, params)


@pytest.mark.live
def test_the_eval_graph_reads_the_mirrored_eval(live_client: TrajectDbClient):
    from datetime import UTC, datetime

    builder = EvalMetricsQueryBuilder("quality", PROJECT, start_date=datetime(2023, 11, 14, tzinfo=UTC), end_date=datetime(2023, 11, 15, tzinfo=UTC))
    [point] = live_client.query(*builder.build()).as_dicts()
    assert (point["value"], point["sample_count"]) == (pytest.approx(80.0), 1)
