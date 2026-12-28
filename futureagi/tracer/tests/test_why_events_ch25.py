"""The prompt, model and tool statements run on a real ClickHouse: each keeps
only the project's spans of its type in the window, the unlinked span keeps
the template version it sent, and the tool read counts each tool's latest live
spans per hour and refuses more groups than its cap. The eval hash statements
run on both eval logger tables: the column lookup counts the hash columns as
they are added, and the hash read keeps only live, scored rows of the asked
configs in the window."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from clickhouse_driver.errors import ServerException

from conftest import _ch_test_native_client, _ch_test_owned_database
from tracer.services.clickhouse.read_budget import (
    is_clickhouse_api_read_unavailable_error,
)
from tracer.services.clickhouse.v2.query_builders import why_events
from tracer.services.why.collectors import agent

pytestmark = pytest.mark.integration

PROJECT = uuid.UUID("00000000-0000-4000-8000-0000000000a1")
OTHER = uuid.UUID("00000000-0000-4000-8000-0000000000a2")
H0 = datetime(2026, 11, 30, 10)
VERSION = uuid.UUID("00000000-0000-4000-8000-0000000000b1")

# The columns these statements read, and the production hourly projection.
SPANS_DDL = """
CREATE TABLE spans (
    project_id UUID,
    observation_type String,
    start_time DateTime64(6, 'UTC'),
    id String,
    name String DEFAULT '',
    prompt_version_id Nullable(UUID),
    attrs_string Map(LowCardinality(String), String) DEFAULT map(),
    status String DEFAULT 'OK',
    model String DEFAULT '',
    provider String DEFAULT '',
    cost Float64 DEFAULT 0,
    total_tokens Int32 DEFAULT 0,
    prompt_tokens Int32 DEFAULT 0,
    completion_tokens Int32 DEFAULT 0,
    latency_ms Int32 DEFAULT 0,
    is_deleted UInt8 DEFAULT 0,
    _version UInt64 DEFAULT 1,
    PROJECTION proj_metrics_hourly (
        SELECT project_id, toStartOfHour(start_time) AS hour, observation_type,
            status, model, provider, countState(), sumState(cost),
            sumState(total_tokens), sumState(prompt_tokens),
            sumState(completion_tokens),
            quantilesTDigestState(0.5, 0.95, 0.99)(latency_ms)
        GROUP BY project_id, hour, observation_type, status, model, provider
    )
) ENGINE = ReplacingMergeTree(_version, is_deleted)
ORDER BY (project_id, start_time, id)
SETTINGS deduplicate_merge_projection_mode = 'rebuild'
"""

ATTRS = {
    "gen_ai.prompt.template.name": "Support",
    "gen_ai.prompt.template.version": "v2",
}
ROWS = [
    (PROJECT, "llm", H0, "a", VERSION, {}, "gpt-4o", "openai"),
    (PROJECT, "llm", H0 + timedelta(hours=1), "b", None, ATTRS, "claude", ""),
    (PROJECT, "tool", H0, "c", None, {}, "", ""),
    (OTHER, "llm", H0, "d", VERSION, {}, "gpt-4o", "openai"),
    (PROJECT, "llm", H0 - timedelta(days=3), "e", VERSION, {}, "gpt-4o", "openai"),
]
MINUTE = timedelta(minutes=1)
TOOL_COLUMNS = (
    "INSERT INTO spans (project_id, observation_type, start_time, id, name,"
    " status, latency_ms, is_deleted, _version) VALUES"
)
# Two tools of the project in one hour, one of them again the next hour; one
# latency per tool and hour, so the slowest 1 in 20 is exact. The other
# project's span and the span before the window are not read.
TOOLS = [
    (PROJECT, "tool", H0, "s1", "search", "OK", 300, 0, 1),
    (PROJECT, "tool", H0 + 10 * MINUTE, "s2", "search", "ERROR", 300, 0, 1),
    (PROJECT, "tool", H0 + 30 * MINUTE, "f1", "fetch", "OK", 50, 0, 1),
    (PROJECT, "tool", H0 + timedelta(hours=1), "s3", "search", "OK", 200, 0, 1),
    (OTHER, "tool", H0, "x1", "search", "ERROR", 900, 0, 1),
    (PROJECT, "tool", H0 - timedelta(days=3), "s0", "search", "OK", 700, 0, 1),
]
# A live span, deleted later in a part of its own that is never merged.
GONE = (PROJECT, "tool", H0 + 20 * MINUTE, "gone", "search", "ERROR", 5000)


@pytest.fixture(scope="module")
def ch():
    with _ch_test_owned_database("test_why_events_") as database:
        with _ch_test_native_client(database=database) as client:
            client.execute(SPANS_DDL)
            # Every version stays in its own part, so the read itself must
            # keep only the latest one.
            client.execute("SYSTEM STOP MERGES spans")
            client.execute(
                "INSERT INTO spans (project_id, observation_type, start_time, id,"
                " prompt_version_id, attrs_string, model, provider) VALUES",
                ROWS,
            )
            client.execute(TOOL_COLUMNS, [*TOOLS, (*GONE, 0, 1)])
            client.execute(TOOL_COLUMNS, [(*GONE, 1, 2)])
            yield client


def fetch(client, sql, params):
    rows, columns = client.execute(sql, params, with_column_types=True)
    names = [name for name, _ in columns]
    return [dict(zip(names, row, strict=True)) for row in rows]


def run(client, build):
    sql, params = build(PROJECT, H0 - timedelta(hours=1), H0 + timedelta(hours=2))
    return fetch(client, sql, params)


def test_prompt_reads_split_linked_and_unlinked_llm_spans(ch):
    linked = run(ch, why_events.prompt_linked_query)
    assert [(r["version_id"], r["template_version"], r["n"]) for r in linked] == [
        (str(VERSION), "", 1)
    ]
    unlinked = run(ch, why_events.prompt_unlinked_query)
    assert [
        (r["version_id"], r["template_name"], r["template_version"], r["n"])
        for r in unlinked
    ] == [("", "Support", "v2", 1)]


def test_releases_are_unread_on_a_spans_table_without_their_column(ch):
    """This table has no ``release`` column: the server's own refusal reads
    as an answer the lane could not get, not as a fault."""
    project = SimpleNamespace(id=PROJECT)
    start, end = (at.replace(tzinfo=UTC) for at in (H0, H0 + timedelta(hours=2)))

    def read(sql, params):
        return fetch(ch, sql, params)

    assert agent._span_releases(project, start, end, read) is None
    with pytest.raises(ServerException):
        agent._span_releases(project, start, end, lambda *_: fetch(ch, "SELECT", {}))


def test_model_ramp_reads_the_project_hourly_llm_counts(ch):
    rows = run(ch, why_events.model_ramp_query)
    assert [(r["model"], r["provider"], r["n"]) for r in rows] == [
        ("gpt-4o", "openai", 1),
        ("claude", "", 1),
    ]


CONFIG = uuid.UUID("00000000-0000-4000-8000-0000000000c1")
OTHER_CONFIG = uuid.UUID("00000000-0000-4000-8000-0000000000c2")

# The eval logger columns the hash statements read, without the hash columns.
EVAL_V2_DDL = """
CREATE TABLE tracer_eval_logger_v2 (
    id UUID,
    custom_eval_config_id UUID,
    created_at DateTime64(3, 'UTC'),
    updated_at DateTime64(3, 'UTC') DEFAULT created_at,
    error UInt8 DEFAULT 0,
    output_str Nullable(String),
    is_deleted UInt8 DEFAULT 0,
    _version UInt64
) ENGINE = ReplacingMergeTree(_version, is_deleted)
ORDER BY (custom_eval_config_id, created_at, id)
"""
# Its layout is the product's own (``schema.CDC_EVAL_LOGGER``), which FINAL
# merges by: the sort key, the partitions and the config's bloom index.
EVAL_LEGACY_DDL = """
CREATE TABLE tracer_eval_logger (
    id UUID,
    trace_id Nullable(UUID),
    custom_eval_config_id UUID DEFAULT '00000000-0000-0000-0000-000000000000',
    created_at DateTime64(6, 'UTC'),
    updated_at DateTime64(6, 'UTC') DEFAULT created_at,
    config_hash Nullable(String),
    status LowCardinality(String) DEFAULT 'completed',
    error UInt8 DEFAULT 0,
    output_str Nullable(String),
    deleted UInt8 DEFAULT 0,
    _peerdb_is_deleted UInt8 DEFAULT 0,
    _peerdb_version Int64,
    INDEX idx_custom_eval_config_id custom_eval_config_id
        TYPE bloom_filter GRANULARITY 1
) ENGINE = ReplacingMergeTree(_peerdb_version)
PARTITION BY toYYYYMM(created_at)
ORDER BY (trace_id, custom_eval_config_id, id)
SETTINGS index_granularity = 8192, allow_nullable_key = 1
"""


def eval_id(n):
    return uuid.UUID(f"00000000-0000-4000-8000-0000000001{n:02d}")


def trace_of(n):
    """The trace row ``n`` scored; none for a session's rows (even ones)."""
    return None if n % 2 == 0 else uuid.UUID(int=0xB00 + n)


def has_hash_column(client, table):
    return fetch(client, *why_events.eval_hash_column_query(table))[0]["n"]


def hash_rows(client, table):
    sql, params = why_events.eval_hash_query(
        [CONFIG], H0 - timedelta(hours=1), H0 + timedelta(hours=2), table
    )
    return fetch(client, sql, params)


def hash_counts(client, table):
    return sorted(
        (r["hour"].replace(tzinfo=None), r["config_id"], r["definition_hash"], r["n"])
        for r in hash_rows(client, table)
    )


def first_scored(client, table, definition):
    [row] = [r for r in hash_rows(client, table) if r["definition_hash"] == definition]
    return row["first_at"].replace(tzinfo=None)


EXPECTED_COUNTS = [
    (H0, str(CONFIG), "aaa", 2),
    (H0 + timedelta(hours=1), str(CONFIG), "", 1),
    (H0 + timedelta(hours=1), str(CONFIG), "bbb", 1),
]


def test_eval_hash_reads_on_the_v2_table(ch):
    table = "tracer_eval_logger_v2"
    ch.execute(EVAL_V2_DDL)
    assert has_hash_column(ch, table) == 0
    ch.execute(f"ALTER TABLE {table} ADD COLUMN config_hash Nullable(String)")
    assert has_hash_column(ch, table) == 1
    ch.execute(
        f"ALTER TABLE {table} ADD COLUMN status LowCardinality(String)"
        " DEFAULT 'completed'"
    )
    assert has_hash_column(ch, table) == len(why_events.EVAL_HASH_COLUMNS)
    later = H0 + timedelta(hours=1, minutes=5)
    insert = (
        f"INSERT INTO {table} (id, custom_eval_config_id, created_at, config_hash,"
        " is_deleted, _version) VALUES"
    )
    ch.execute(
        insert,
        [
            (eval_id(1), CONFIG, H0, "aaa", 0, 1),
            (eval_id(2), CONFIG, H0, "old", 0, 1),
            (eval_id(3), CONFIG, later, "bbb", 0, 1),
            (eval_id(4), CONFIG, later, None, 0, 1),
            (eval_id(5), CONFIG, H0, "aaa", 0, 1),
            # Another config, and a row outside the window.
            (eval_id(6), OTHER_CONFIG, H0, "aaa", 0, 1),
            (eval_id(7), CONFIG, H0 - timedelta(days=1), "aaa", 0, 1),
        ],
    )
    # Newer versions in their own part, so the read collapses them itself:
    # row 2 changes its hash and row 5 is deleted, so it does not count.
    ch.execute(
        insert,
        [
            (eval_id(2), CONFIG, H0, "aaa", 0, 2),
            (eval_id(5), CONFIG, H0, "aaa", 1, 2),
        ],
    )
    # Rows not scored, earlier in the hour: a hash only a pending row carries,
    # and a failed row of a hash that was scored later in the hour.
    hour = H0 + timedelta(hours=1)
    ch.execute(
        f"INSERT INTO {table} (id, custom_eval_config_id, created_at, config_hash,"
        " status, error, is_deleted, _version) VALUES",
        [
            (eval_id(8), CONFIG, hour, "ccc", "pending", 0, 0, 1),
            (eval_id(9), CONFIG, hour, "bbb", "completed", 1, 0, 1),
        ],
    )
    # Row 3 was queued at ``later`` and scored after: when bbb was first scored.
    scored = later + timedelta(minutes=10)
    ch.execute(
        f"INSERT INTO {table} (id, custom_eval_config_id, created_at, updated_at,"
        " config_hash, is_deleted, _version) VALUES",
        [(eval_id(3), CONFIG, later, scored, "bbb", 0, 2)],
    )
    assert hash_counts(ch, table) == EXPECTED_COUNTS
    assert first_scored(ch, table, "bbb") == scored


def test_eval_hash_reads_on_the_legacy_table(ch):
    table = "tracer_eval_logger"
    ch.execute(EVAL_LEGACY_DDL)
    # Every version stays in its own part: the read keeps the newest one.
    ch.execute(f"SYSTEM STOP MERGES {table}")
    assert has_hash_column(ch, table) == len(why_events.EVAL_HASH_COLUMNS)
    later = H0 + timedelta(hours=1, minutes=5)

    def insert(columns, rows):
        """One part of ``rows``: (row number, its other columns...)."""
        ch.execute(
            f"INSERT INTO {table} (id, trace_id, custom_eval_config_id, created_at,"
            f" config_hash, {columns}, _peerdb_version) VALUES",
            [(eval_id(n), trace_of(n), *rest) for n, *rest in rows],
        )

    removed = "deleted, _peerdb_is_deleted"
    insert(
        removed,
        [
            (1, CONFIG, H0, "aaa", 0, 0, 1),
            (2, CONFIG, H0, "old", 0, 0, 1),
            (3, CONFIG, later, "bbb", 0, 0, 1),
            (4, CONFIG, later, None, 0, 0, 1),
            (5, CONFIG, H0, "aaa", 0, 0, 1),
            (6, CONFIG, H0, "aaa", 0, 0, 1),
            (7, OTHER_CONFIG, H0, "aaa", 0, 0, 1),
        ],
    )
    # Another config's rows alone: a part the config's index skips.
    insert(removed, [(n, OTHER_CONFIG, H0, "aaa", 0, 0, 1) for n in (10, 11)])
    # Newer versions in their own part: row 2, a session's, scored with
    # another definition, row 5 deleted in the app, row 6 removed by the
    # sync. Neither of the last two counts.
    insert(
        removed,
        [
            (2, CONFIG, H0, "aaa", 0, 0, 2),
            (5, CONFIG, H0, "aaa", 1, 0, 2),
            (6, CONFIG, H0, "aaa", 0, 1, 2),
        ],
    )
    # Rows not scored, earlier in the hour: a hash only a skipped row carries,
    # and a failed row of a hash that was scored later in the hour.
    hour = H0 + timedelta(hours=1)
    insert(
        "status, error",
        [
            (8, CONFIG, hour, "ccc", "skipped", 0, 1),
            (9, CONFIG, hour, "bbb", "", 1, 1),
        ],
    )
    # Row 3 was queued at ``later`` and scored after: when bbb was first scored.
    scored = later + timedelta(minutes=10)
    insert("updated_at", [(3, CONFIG, later, "bbb", scored, 2)])
    assert hash_counts(ch, table) == EXPECTED_COUNTS
    assert first_scored(ch, table, "bbb") == scored


def test_tool_read_counts_each_tools_latest_live_spans_per_hour(ch):
    rows = run(ch, why_events.tool_shift_query)
    # The unnamed tool span, the other project's span, the span before the
    # window and the deleted span are not counted.
    found = sorted(
        (r["hour"].replace(tzinfo=None), r["tool"], r["n"], r["errors"], r["p95_ms"])
        for r in rows
    )
    assert found == [
        (H0, "fetch", 1, 0, 50.0),
        (H0, "search", 2, 1, 300.0),
        (H0 + timedelta(hours=1), "search", 1, 0, 200.0),
    ]


def test_tool_read_refuses_more_groups_than_its_cap(ch):
    sql, params = why_events.tool_shift_query(
        PROJECT, H0 - timedelta(hours=1), H0 + timedelta(hours=2)
    )
    assert params["group_rows"] == why_events.MAX_RESULT_ROWS
    with pytest.raises(ServerException) as refused:
        ch.execute(sql, {**params, "group_rows": 1})
    # The lane reads unavailable, as for any read over its budget.
    assert is_clickhouse_api_read_unavailable_error(refused.value)
