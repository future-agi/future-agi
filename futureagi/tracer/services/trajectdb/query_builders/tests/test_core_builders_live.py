"""Live SQL contract tests for WS-CH-04.

The suite is intentionally small and deterministic.  It uses one isolated
project id, inserts the native span rows and the WS-CH-01 dimension/score/tag
rows, then executes every core builder through the real HTTP client.

Set ``TRAJECTDB_TEST_URL`` to an already running node to avoid starting a
sidecar.  The default is the requested ephemeral ``14424`` endpoint.
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import time
import urllib.request

import pytest

from tracer.services.trajectdb.apply_schema import SchemaApplier, TrajectDBHTTP
from tracer.services.trajectdb.client import TrajectDbClient
from tracer.services.trajectdb.query_builders import (
    SessionAnalyticsQueryBuilder,
    SessionDetailQueryBuilder,
    SessionListQueryBuilder,
    SpanListQueryBuilder,
    TraceDetailQueryBuilder,
    TraceListQueryBuilder,
    UserListQueryBuilder,
    VoiceCallListQueryBuilder,
)

PROJECT = f"ws_ch04_project_{os.getpid()}"
START = "2023-11-14T00:00:00Z"
END = "2023-11-15T00:00:00Z"
FILTERS = [{"column_id": "start_time", "filter_config": {"filter_type": "datetime", "filter_op": "between", "filter_value": [START, END]}}]


def _ready(url: str) -> bool:
    try:
        request = urllib.request.Request(url + "/", data=b"SELECT 1 FORMAT JSONCompact", method="POST")
        with urllib.request.urlopen(request, timeout=0.5) as response:
            return response.status == 200 and b'"data"' in response.read(256)
    except Exception:
        return False


@pytest.fixture(scope="module")
def live_client(tmp_path_factory: pytest.TempPathFactory):
    url = os.environ.get("TRAJECTDB_TEST_URL", "http://127.0.0.1:14424")
    process: subprocess.Popen[str] | None = None
    if not _ready(url):
        binary = (
            os.environ.get("TRAJECTDB_BINARY")
            or os.environ.get("TRAJECTDB_TEST_BINARY")
            or shutil.which("trajectdb")
            or ""
        )
        if not binary:
            pytest.skip("no trajectdb binary: set TRAJECTDB_TEST_BINARY")
        data = tmp_path_factory.mktemp("tdb-ch04-test")
        process = subprocess.Popen(
            [binary, "serve", "--data", str(data), "--bind", "127.0.0.1:14424", "--health-bind", "127.0.0.1:14425", "--allow-insecure-bind"],
            env={**os.environ, "TRAJECTDB_AUTO_COST_ESTIMATION": "false"},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        for _ in range(80):
            if _ready(url):
                break
            time.sleep(0.05)
        else:
            process.kill()
            pytest.skip("TrajectDB v1.14.2 did not become ready")
    client = TrajectDbClient(url, timeout_seconds=10)
    SchemaApplier(TrajectDBHTTP(url)).apply()
    _seed(client)
    try:
        yield client
    finally:
        try:
            # Built-in spans/scores retain rows until the isolated data dir is
            # removed.  Custom tables support DELETE on nodes that implement
            # the WS-CH-01 mutation contract, so cleanup is best effort.
            for table in ("spans", "scores", "curated_end_users", "curated_trace_sessions", "saved_tags"):
                try:
                    client.command(f"DELETE FROM {table} WHERE project_id = '{PROJECT}'")
                except Exception:
                    pass
        finally:
            client.close()
            if process is not None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()


def _seed(client: TrajectDbClient) -> None:
    rows = [
        {"trace_id": "tdb-trace-1", "span_id": "tdb-span-root", "project_id": PROJECT, "parent_span_id": "", "name": "conversation", "kind": "conversation", "observation_type": "conversation", "trace_name": "Live trace", "status": "OK", "start_ns": 1_700_000_000_000_000_000, "end_ns": 1_700_000_001_000_000_000, "session_id": "tdb-session-1", "trace_session_id": "tdb-session-1", "user_id": "tdb-user-1", "cost_usd": 1.25, "input_tokens": 2, "output_tokens": 3, "total_tokens": 5, "tags": ["Prod", "Voice"], "attributes": {"Region": "US"}, "environment": "production", "release": "2026.12", "cost_unknown": 0, "eval_status": "passed"},
        {"trace_id": "tdb-trace-1", "span_id": "tdb-span-child", "project_id": PROJECT, "parent_span_id": "tdb-span-root", "name": "llm", "observation_type": "llm", "status": "OK", "start_ns": 1_700_000_000_100_000_000, "end_ns": 1_700_000_000_900_000_000, "session_id": "tdb-session-1", "trace_session_id": "tdb-session-1", "user_id": "tdb-user-1", "cost_usd": 0.5, "input_tokens": 4, "output_tokens": 6, "total_tokens": 10, "input_text": "hello", "output_text": "world", "tags": ["Prod"], "attributes": {"Region": "US"}, "environment": "production", "release": "2026.12", "cost_unknown": 0},
    ]
    client.insert_rows("spans", rows, idempotency_key="ws-ch04-spans", check_columns=False)
    client.insert_rows("pg_tracer_eval_logger", [{"id": "tdb-eval-1", "_peerdb_version": 1, "custom_eval_config_id": "quality", "trace_id": "tdb-trace-1", "observation_span_id": "tdb-span-root", "target_type": "span", "output_bool": True, "status": "completed", "error": False, "deleted": False, "created_at": "2023-11-14 22:13:21+00", "updated_at": "2023-11-14 22:13:21+00"}], idempotency_key="ws-ch04-evals")
    client.insert_rows("curated_end_users", [{"project_id": PROJECT, "org_id": "org", "end_user_id": "tdb-user-1", "user_id": "ann", "user_id_type": "email", "metadata": "{}", "first_seen": "2023-11-14 00:00:00.000000", "version": 1, "is_deleted": 0}], idempotency_key="ws-ch04-users")
    client.insert_rows("curated_trace_sessions", [{"project_id": PROJECT, "org_id": "org", "trace_session_id": "tdb-session-1", "first_seen": "2023-11-14 00:00:00.000000", "version": 1, "is_deleted": 0}], idempotency_key="ws-ch04-sessions")
    client.insert_rows("saved_tags", [{"project_id": PROJECT, "entity_type": "trace", "entity_id": "tdb-trace-1", "tags": '["Prod"]', "organization_id": "org", "version": 1, "is_deleted": 0}], idempotency_key="ws-ch04-tags")


def _builder_kwargs() -> dict[str, object]:
    return {"project_id": PROJECT, "filters": FILTERS, "page_number": 0, "page_size": 20}


@pytest.mark.live
def test_every_core_list_builder_executes_and_returns_seeded_rows(live_client: TrajectDbClient) -> None:
    builders = (TraceListQueryBuilder, SpanListQueryBuilder, SessionListQueryBuilder, UserListQueryBuilder, VoiceCallListQueryBuilder)
    results = []
    for builder_class in builders:
        query, params = builder_class(**_builder_kwargs()).build()
        result = live_client.query(query, params)
        results.append(result)
        assert result.row_count >= 0
        assert "FINAL" not in query.upper()
        assert "SETTINGS" not in query.upper()
    assert results[0].rows[0][1] == "tdb-trace-1"
    assert results[1].rows[0][1] == "tdb-trace-1"
    assert results[2].rows[0][1] == "tdb-session-1"
    [user] = results[3].as_dicts()
    assert (user["end_user_id"], user["user_id"]) == ("tdb-user-1", "ann")
    assert results[4].rows[0][1] == "tdb-trace-1"


@pytest.mark.live
def test_every_core_detail_builder_executes(live_client: TrajectDbClient) -> None:
    detail = TraceDetailQueryBuilder(project_id=PROJECT, trace_id="tdb-trace-1")
    analytics = SessionAnalyticsQueryBuilder(project_id=PROJECT, filters=FILTERS)
    session = SessionDetailQueryBuilder(project_id=PROJECT, session_ids=["tdb-session-1"])
    queries = [detail.build(), session.build(), session.build_traces_query(limit=10, offset=0), analytics.build_session_metrics_query(["tdb-session-1"]), analytics.build_user_stats_query("tdb-user-1"), analytics.build_session_navigation_query()]
    for query, params in queries:
        result = live_client.query(query, params)
        assert result.row_count >= 0
        assert "FINAL" not in query.upper()
        assert "argMax" not in query


@pytest.mark.live
def test_a_page_reads_its_evals_from_the_mirror(live_client: TrajectDbClient) -> None:
    kwargs = {**_builder_kwargs(), "eval_config_ids": ["quality"]}
    [of_trace] = live_client.query(*TraceListQueryBuilder(**kwargs).build_eval_query(["tdb-trace-1"])).as_dicts()
    [of_span] = live_client.query(*SpanListQueryBuilder(**kwargs).build_eval_query(["tdb-span-root"])).as_dicts()
    [of_user] = live_client.query(*UserListQueryBuilder(**kwargs).build_eval_query(["tdb-user-1"])).as_dicts()
    assert of_trace["score_id"] == of_span["score_id"] == "tdb-eval-1"
    assert of_trace["pass"] is True
    assert of_user == {"user_id": "tdb-user-1", "eval_count": 1}


def test_filter_compiler_preserves_case_sensitive_array_membership() -> None:
    from tracer.services.trajectdb.query_builders.filters import compile_filters
    sql, params = compile_filters([{"column_id": "saved_tags", "filter_config": {"filter_op": "contains", "filter_value": ["Prod"]}}])
    assert "arrayExists" in sql
    assert "tag = wanted" in sql
    assert params["tags_1"] == ("Prod",)
