"""Live proof that Observe's Output "equals" filter finds every matching trace.

600 root spans across a six-hour window, five of them carrying the output
``lighthouse-birch`` (plain, and as a JSON-encoded string scalar). The bounded
trace reader must return exactly those five, through the same SYSTEM_METRIC
``in`` leaf the Observe filter panel sends. A decoy trace keeps the value only
in its typed attribute map, which the old fallback compared, and must not
match.

This module issues DDL and DML as an admin user, so it opts in explicitly
before it opens a socket: see ``_live_native_port``.
"""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta

import pytest
from clickhouse_driver import Client

from tracer.selectors.trace_filter_reads import read_bounded_filter_page
from tracer.services.clickhouse.query_service import QueryResult
from tracer.services.clickhouse.v2.query_builders.trace_list import (
    TraceListQueryBuilderV2,
)
from tracer.services.clickhouse.v2.trajectory_hydration import (
    TrajectoryReadState,
    pinned_read_state,
)

pytestmark = pytest.mark.integration

CH_HOST = os.environ.get("CH25_HOST", "127.0.0.1")
CH_USER = os.environ.get("CH25_USER", "default")
CH_PASSWORD = os.environ.get("CH25_PASSWORD", "")

LIVE_CH_TESTS_ENV_VAR = "FI_LIVE_CH_TESTS"

# Native ports a developer host keeps pointed at shared ClickHouse clusters.
# This suite creates and drops objects, so it refuses them outright rather
# than trusting whoever exported the variable to have meant the test stack.
REFUSED_NATIVE_PORTS = frozenset({19000, 19001, 19002, 19010, *range(18230, 18233)})


def _live_native_port() -> int:
    """Return the opted-into native port, or skip before any socket is opened.

    There is deliberately no default and no fallback chain onto a sibling
    variable. An unpinned run must not resolve to whatever happens to be
    listening on a well-known port: on a developer host those are held by
    port-forwards to shared clusters, and this suite runs ``CREATE``/``INSERT``
    as an admin user. The caller names the disposable stack, or gets a skip.
    """

    if os.environ.get(LIVE_CH_TESTS_ENV_VAR) != "1":
        pytest.skip(f"live ClickHouse tests are opt-in: set {LIVE_CH_TESTS_ENV_VAR}=1")

    raw_port = os.environ.get("CH25_NATIVE_PORT", "").strip()
    if not raw_port:
        pytest.skip(
            "CH25_NATIVE_PORT is not set; this suite will not guess a "
            "ClickHouse port for a test that writes"
        )
    try:
        port = int(raw_port)
    except ValueError:
        pytest.skip(f"CH25_NATIVE_PORT={raw_port!r} is not a port number")

    if port in REFUSED_NATIVE_PORTS:
        pytest.skip(
            f"refusing to write to ClickHouse on port {port}: that port is "
            "reserved for port-forwards to shared clusters on this host"
        )
    return port


@pytest.fixture(scope="module")
def ch_port() -> int:
    return _live_native_port()


@pytest.fixture(scope="module")
def ch_client(ch_port: int):
    client = Client(
        host=CH_HOST,
        port=ch_port,
        user=CH_USER,
        password=CH_PASSWORD,
        connect_timeout=3,
        settings={"optimize_on_insert": 0},
    )
    try:
        client.execute("SELECT 1")
    except Exception as exc:  # pragma: no cover - environment guard
        pytest.skip(f"CH 25.3 not reachable on {CH_HOST}:{ch_port} ({exc!r})")
    return client


PROJECT_ID = "00000000-0000-4000-8000-0000000000b2"
WINDOW_END = datetime(2025, 1, 1, 12, 0)
WINDOW_START = WINDOW_END - timedelta(hours=6)
VALUE = "lighthouse-birch"
TRACE_COUNT = 600
# Spread over the window so no single slice holds them all.
PLAIN_MATCHES = (4, 297, 571)
JSON_MATCHES = (138, 455)
CASE_DECOY = 60
SUFFIX_DECOY = 61
ATTRIBUTE_DECOY = 62


@pytest.fixture()
def content_span_table(ch_client):
    table = f"_test_observe_io_filter_{uuid.uuid4().hex[:8]}"
    ch_client.execute(
        f"""
        CREATE TABLE {table} (
            id String,
            project_id UUID,
            trace_id String,
            parent_span_id Nullable(String),
            trace_name String,
            trace_session_id Nullable(String),
            project_version_id Nullable(UUID),
            name String,
            service_name String DEFAULT '',
            observation_type String DEFAULT 'span',
            status Nullable(String),
            start_time DateTime64(6, 'UTC'),
            end_time Nullable(DateTime64(6, 'UTC')),
            latency_ms Nullable(Float64),
            cost Nullable(Float64),
            total_tokens Nullable(Int64),
            prompt_tokens Nullable(Int64),
            completion_tokens Nullable(Int64),
            model Nullable(String),
            provider Nullable(String),
            end_user_id Nullable(UUID),
            created_at DateTime64(6, 'UTC'),
            is_deleted UInt8,
            _version UInt64,
            input String DEFAULT '',
            output String DEFAULT '',
            attrs_string Map(String, String),
            attrs_number Map(String, Float64),
            attrs_bool Map(String, UInt8),
            attributes_extra String
        )
        ENGINE = ReplacingMergeTree(_version, is_deleted)
        ORDER BY (
            project_id,
            observation_type,
            service_name,
            toStartOfHour(start_time),
            trace_id,
            id
        )
        SETTINGS index_granularity = 16
        """
    )
    ch_client.execute(f"SYSTEM STOP MERGES {table}")
    try:
        yield table
    finally:
        ch_client.execute(f"DROP TABLE {table}")


def _output_for(index: int) -> tuple[str, dict[str, str]]:
    if index in PLAIN_MATCHES:
        return VALUE, {}
    if index in JSON_MATCHES:
        return f'"{VALUE}"', {}
    if index == CASE_DECOY:
        return VALUE.upper(), {}
    if index == SUFFIX_DECOY:
        return f"{VALUE}-2", {}
    if index == ATTRIBUTE_DECOY:
        return "something else", {"output": VALUE}
    return f"reply {index}", {}


def _row(index: int) -> dict:
    moment = WINDOW_START + timedelta(seconds=30 * index)
    output, attrs = _output_for(index)
    return {
        "id": f"span-{index:03d}",
        "project_id": uuid.UUID(PROJECT_ID),
        "trace_id": f"trace-{index:03d}",
        "parent_span_id": "",
        "trace_name": "root",
        "trace_session_id": None,
        "project_version_id": None,
        "name": "root",
        "service_name": "svc",
        "observation_type": "span",
        "status": "ok",
        "start_time": moment,
        "end_time": moment,
        "latency_ms": 1.0,
        "cost": None,
        "total_tokens": None,
        "prompt_tokens": None,
        "completion_tokens": None,
        "model": None,
        "provider": None,
        "end_user_id": None,
        "created_at": moment,
        "is_deleted": 0,
        "_version": 1,
        "input": f"question {index}",
        "output": output,
        "attrs_string": attrs,
        "attrs_number": {},
        "attrs_bool": {},
        "attributes_extra": "",
    }


def _filters(op: str, value):
    return [
        {
            "column_id": "created_at",
            "filter_config": {
                "filter_type": "datetime",
                "filter_op": "between",
                "filter_value": [WINDOW_START.isoformat(), WINDOW_END.isoformat()],
            },
        },
        {
            "column_id": "output",
            "filter_config": {
                "col_type": "SYSTEM_METRIC",
                "filter_type": "text",
                "filter_op": op,
                "filter_value": value,
            },
        },
    ]


def _page(ch_client, table, filters, *, page_size=25):
    class LocalTraceBuilder(TraceListQueryBuilderV2):
        TABLE = table

    class LocalAnalytics:
        def execute_ch_query(self, query, params, *, timeout_ms, settings):
            data, schema = ch_client.execute(
                query,
                params,
                settings={
                    **settings,
                    "max_execution_time": max(timeout_ms / 1000, 5.0),
                },
                with_column_types=True,
            )
            names = [name for name, _type in schema]
            mapped = [dict(zip(names, values, strict=True)) for values in data]
            return QueryResult(
                data=mapped,
                row_count=len(mapped),
                backend_used="clickhouse",
                query_time_ms=0.0,
            )

    with pinned_read_state(TrajectoryReadState.NOT_READY):
        return read_bounded_filter_page(
            builder=LocalTraceBuilder(project_id=PROJECT_ID, filters=filters),
            analytics=LocalAnalytics(),
            filters=filters,
            key_field="trace_id",
            page_number=0,
            page_size=page_size,
            deadline_ms=20_000,
        )


EXPECTED = sorted(f"trace-{index:03d}" for index in (*PLAIN_MATCHES, *JSON_MATCHES))


@pytest.mark.parametrize(
    ("op", "value"),
    [("in", [VALUE]), ("equals", VALUE)],
    ids=["in", "equals"],
)
def test_output_filter_returns_exactly_the_matching_traces(
    ch_client, content_span_table, op, value
):
    ch_client.execute(
        f"INSERT INTO {content_span_table} VALUES",
        [_row(index) for index in range(TRACE_COUNT)],
    )

    page = _page(ch_client, content_span_table, _filters(op, value))

    assert sorted(item["trace_id"] for item in page.rows) == EXPECTED
    assert page.complete


def test_output_contains_sees_the_unwrapped_value(ch_client, content_span_table):
    ch_client.execute(
        f"INSERT INTO {content_span_table} VALUES",
        [_row(index) for index in range(TRACE_COUNT)],
    )

    page = _page(ch_client, content_span_table, _filters("contains", "house-bir"))

    # The case decoy differs in case only; the suffix decoy contains the text.
    expected = sorted([*EXPECTED, f"trace-{SUFFIX_DECOY:03d}"])
    assert sorted(item["trace_id"] for item in page.rows) == expected
