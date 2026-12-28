"""The All projects filter fields of a large project, read on a real ClickHouse
over some of the window's hours (``scope._ORG_HOURS_VALUES_SQL``).

Every value the project sent is listed, one sent only in a busy hour or only
in the last one too, with about the traces a read of every span counts; and
the busy hour's blocks left out are dropped by the index, not read.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from conftest import _ch_test_native_client, _ch_test_owned_database
from tracer.services.clickhouse.read_budget import ReadDeadline
from tracer.services.clickhouse.v2 import query_service
from tracer.services.topics import scope

pytestmark = pytest.mark.integration

END = datetime(2026, 12, 8, 6, tzinfo=UTC)
WINDOW = (END - timedelta(hours=48), END)
# A million rows in one hour, 2,000 in each other.
BUSY = "7c000000-0000-4000-8000-0000000b0001"
# Traces of ten spans over six hours, 2,000 of them started in every hour.
LONG = "7c000000-0000-4000-8000-0000000b0002"

# The columns the read takes, under the production key, partition and blocks.
_SPANS_DDL = """
CREATE TABLE spans (
    project_id UUID,
    observation_type LowCardinality(String),
    service_name LowCardinality(String) DEFAULT 'api',
    start_time DateTime64(6, 'UTC'),
    trace_id String,
    id String,
    parent_span_id String DEFAULT '',
    name String DEFAULT '',
    status LowCardinality(String) DEFAULT 'OK',
    model LowCardinality(String) DEFAULT '',
    provider LowCardinality(String) DEFAULT '',
    prompt_version_id Nullable(UUID),
    prompt_label_id Nullable(UUID),
    is_deleted UInt8 DEFAULT 0,
    _version UInt64 DEFAULT 1
) ENGINE = ReplacingMergeTree(_version, is_deleted)
PARTITION BY toDate(start_time)
PRIMARY KEY (project_id, observation_type, service_name, toStartOfHour(start_time))
ORDER BY (project_id, observation_type, service_name, toStartOfHour(start_time),
    trace_id, id)
SETTINGS index_granularity = 8192
"""
_DICTIONARIES = (
    "CREATE DICTIONARY prompt_dict (id UUID, prompt_name String, "
    "template_version String) PRIMARY KEY id SOURCE(NULL()) "
    "LAYOUT(COMPLEX_KEY_HASHED()) LIFETIME(0)",
    "CREATE DICTIONARY prompt_label_dict (id UUID, name String) PRIMARY KEY id "
    "SOURCE(NULL()) LAYOUT(COMPLEX_KEY_HASHED()) LIFETIME(0)",
)
# ``spans`` of every one of ``traces``, from the hour ``hour`` of the window
# (an expression of ``t``, the trace) and over ``lasting`` hours. One trace in
# ten failed, in a model call and in a tool.
_INSERT = """
INSERT INTO spans (project_id, observation_type, start_time, trace_id, id,
    parent_span_id, name, status, model)
SELECT toUUID(%(project)s), kind,
    addSeconds(%(start)s, 3600 * ({hour}) + r %% 3600
        + intDiv(3600 * %(lasting)s * j, %(spans)s)),
    lower(hex(cityHash64(%(seed)s, t))), toString(n),
    if(j = 0, '', 'root'), if(j = 0, 'run', kind),
    if(r %% 10 = 0 AND j IN (1, 3), 'ERROR', 'OK'),
    if(kind = 'llm', {model}, '')
FROM (
    SELECT number AS n, intDiv(n, %(spans)s) AS t, n %% %(spans)s AS j,
        cityHash64(%(seed)s, t) AS r,
        ['chain', 'llm', 'llm', 'tool', 'retriever'][j %% 5 + 1] AS kind
    FROM numbers(%(traces)s * %(spans)s)
)
"""


def _sent(client, project, seed, traces, hour, model, *, spans=5, lasting=0):
    client.execute(
        _INSERT.format(hour=hour, model=model),
        {
            "project": project,
            "seed": seed,
            "traces": traces,
            "spans": spans,
            "lasting": lasting,
            "start": WINDOW[0],
        },
        # Some of the rows at a time: the test server's memory is shared.
        settings={
            "max_threads": 1,
            "max_block_size": 65_536,
            "min_insert_block_size_rows": 262_144,
        },
    )


@pytest.fixture(scope="module")
def spans_client():
    with (
        _ch_test_owned_database("test_org_fields_") as database,
        _ch_test_native_client(database=database) as client,
    ):
        client.execute(_SPANS_DDL)
        for statement in _DICTIONARIES:
            client.execute(statement)
        usual = "if(modulo(r, 3) = 0, 'large', 'small')"
        last = f"if(modulo(t, 48) = 47 AND modulo(r, 5) = 0, 'released', {usual})"
        _sent(client, BUSY, "usual", 400 * 48, "modulo(t, 48)", last)
        busy = f"if(modulo(r, 2) = 0, 'import', {usual})"
        _sent(client, BUSY, "busy", 200_000, "20", busy)
        # From five hours before the window: those rows are not in it.
        hour = "toInt32(modulo(t, 53)) - 5"
        _sent(client, LONG, "long", 2000 * 53, hour, usual, spans=10, lasting=6)
        # One part a day: how many hours are read follows from the blocks they
        # take, and those from the parts.
        client.execute("OPTIMIZE TABLE spans FINAL")
        yield client


@pytest.fixture
def reads(monkeypatch, spans_client):
    """The product's service, answered by the test's own database."""
    asked: list = []

    class Service:
        def execute_ch_query(self, sql, params, **kwargs):
            asked.append((sql, params))
            rows, columns = spans_client.execute(sql, params, with_column_types=True)
            names = [name for name, _ in columns]
            return SimpleNamespace(
                data=[dict(zip(names, row, strict=True)) for row in rows],
                columns=names,
            )

    monkeypatch.setattr(query_service, "V2AnalyticsQueryService", Service)
    return asked


def _counts(project):
    return {
        (row["field"], row["v"]): row["n"]
        for row in scope._read_org_system_values([project], WINDOW)
    }


@pytest.mark.parametrize("project", [BUSY, LONG])
def test_every_value_is_listed_with_about_its_traces(reads, monkeypatch, project):
    monkeypatch.setattr(scope, "ORG_EXACT_ROWS", 10**9)
    every = _counts(project)
    assert reads[-1][0] == scope._ORG_VALUES_SQL
    monkeypatch.setattr(scope, "ORG_EXACT_ROWS", 400_000)
    monkeypatch.setattr(scope, "ORG_SCAN_ROWS", 200_000)
    found = _counts(project)
    sql, params = reads[-1]
    assert sql == scope._ORG_HOURS_VALUES_SQL
    assert len(params["hours"]) + len(params["in_blocks"]) < 48
    assert found.keys() == every.keys()
    if project == BUSY:
        assert ("model", "import") in found and ("model", "released") in found
        # Sent without a zone: the text is UTC, whatever the server's zone.
        busy = (WINDOW[0] + timedelta(hours=20)).replace(tzinfo=None)
        assert params["in_blocks"] == (busy,)
        assert params["one_block_in"] == 5
        for key, traces in every.items():
            within = 0.25 if traces > 500 else 0.6
            assert found[key] == pytest.approx(traces, rel=within)
    else:
        # Scaled by rows, each trace seen in some hour stood for five or so.
        assert params["stand_for"] > 4
        for key, traces in every.items():
            # A model a trace leaves for an hour or two and comes back to is
            # taken for one that starts again.
            most = 1.8 if key[0] == "model" else 1.25
            assert 0.75 * traces <= found[key] <= most * traces, (key, found, every)
    assert max(found.values()) <= 1.25 * every["node_type", "llm"]


def test_the_blocks_left_out_of_a_busy_hour_are_not_read(reads, monkeypatch):
    monkeypatch.setattr(scope, "ORG_EXACT_ROWS", 400_000)
    monkeypatch.setattr(scope, "ORG_SCAN_ROWS", 200_000)
    _counts(BUSY)
    params = reads[-1][1]
    deadline = ReadDeadline.start(10_000)
    some = scope._org_rows_to_read(params, deadline)
    whole = scope._org_rows_to_read({**params, "one_block_in": 1}, deadline)
    assert whole > 1_000_000
    assert 0 < some < whole / 3
