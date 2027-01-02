"""Per-trace feed tokens and cost on a real ClickHouse: each span counts once,
by its newest version, whether or not the parts that hold its versions merged.

Every span version is an insert of its own into a private database whose
merges are stopped, so all of them are stored side by side when they are read.
"""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest

from conftest import (
    _ch_test_apply_v2_schema,
    _ch_test_owned_database,
    _open_ch_test_http_client,
)
from tracer.services.clickhouse.v2.span_reader import CHSpanReader

pytestmark = pytest.mark.integration

START = datetime(2026, 11, 20, 12, 30, tzinfo=UTC)
FIRST = {
    "latency_ms": 1000,
    "prompt_tokens": 10,
    "completion_tokens": 5,
    "total_tokens": 15,
    "cost": 0.1,
}
UPDATED = {
    "latency_ms": 2000,
    "prompt_tokens": 20,
    "completion_tokens": 8,
    "total_tokens": 28,
    "cost": 0.2,
}

# The columns these tests write, with the spans table's engine and sorting key
# but a nullable cost, which the v2 schema's own column cannot store.
NULLABLE_COST_DDL = """
CREATE TABLE spans (
    project_id UUID,
    observation_type LowCardinality(String),
    service_name LowCardinality(String) DEFAULT '',
    start_time DateTime64(6, 'UTC'),
    end_time Nullable(DateTime64(6, 'UTC')),
    trace_id String,
    id String,
    parent_span_id String DEFAULT '',
    name String,
    status LowCardinality(String) DEFAULT '',
    attrs_string Map(LowCardinality(String), String),
    latency_ms Int32 DEFAULT 0,
    prompt_tokens Int32 DEFAULT 0,
    completion_tokens Int32 DEFAULT 0,
    total_tokens Int32 DEFAULT 0,
    cost Nullable(Float64),
    is_deleted UInt8 DEFAULT 0,
    _version UInt64
) ENGINE = ReplacingMergeTree(_version, is_deleted)
PARTITION BY toDate(start_time)
ORDER BY (project_id, observation_type, service_name, toStartOfHour(start_time),
    trace_id, id)
"""


@contextmanager
def unmerged_spans(database):
    """A client of ``database`` while merges of its spans table are stopped."""
    client = _open_ch_test_http_client(database=database)
    try:
        client.command("SYSTEM STOP MERGES spans")
        yield client
    finally:
        try:
            client.command("SYSTEM START MERGES spans")
        finally:
            client.close()


@pytest.fixture(scope="module")
def store():
    with _ch_test_owned_database("test_feed_totals_versions_") as database:
        _ch_test_apply_v2_schema(database)
        with unmerged_spans(database) as client:
            yield client


@pytest.fixture(scope="module")
def nullable_store():
    with _ch_test_owned_database("test_feed_totals_nullable_") as database:
        client = _open_ch_test_http_client(database=database)
        try:
            client.command(NULLABLE_COST_DDL)
        finally:
            client.close()
        with unmerged_spans(database) as client:
            yield client


def reader_of(client):
    reading = CHSpanReader.__new__(CHSpanReader)
    reading._client = client
    return reading


@pytest.fixture
def reader(store):
    return reader_of(store)


@pytest.fixture
def project():
    return str(uuid.uuid4())


def write(store, project, trace_id, span_id, version, **fields):
    """One version of one span, in a part of its own."""
    row = {
        "project_id": uuid.UUID(project),
        "observation_type": "llm",
        "service_name": "svc",
        "start_time": START,
        "end_time": START + timedelta(seconds=1),
        "trace_id": trace_id,
        "id": span_id,
        "parent_span_id": "",
        "name": "chat",
        "status": "OK",
        "attrs_string": {},
        "is_deleted": 0,
        "_version": version,
        **FIRST,
        **fields,
    }
    store.insert("spans", [list(row.values())], column_names=list(row))


def stored_rows(store, project):
    """How many versions the table holds now, merged or not."""
    return store.query(
        "SELECT count() FROM spans WHERE project_id = %(pid)s",
        parameters={"pid": project},
    ).result_rows[0][0]


def test_an_updated_span_counts_by_its_newest_version(store, reader, project):
    trace_id = str(uuid.uuid4())
    write(store, project, trace_id, "root", 1)
    write(store, project, trace_id, "root", 2, **UPDATED)
    assert stored_rows(store, project) == 2

    assert reader.totals_by_trace_ids([trace_id], [project]) == {
        trace_id: (2000, 20, 8)
    }
    assert reader.cost_by_trace_ids([trace_id], [project]) == {
        trace_id: pytest.approx(0.2)
    }


def test_the_newest_version_wins_when_it_arrived_first(store, reader, project):
    trace_id = str(uuid.uuid4())
    write(store, project, trace_id, "root", 2, **UPDATED)
    write(store, project, trace_id, "root", 1)
    assert stored_rows(store, project) == 2

    assert reader.totals_by_trace_ids([trace_id], [project]) == {
        trace_id: (2000, 20, 8)
    }
    assert reader.cost_by_trace_ids([trace_id], [project]) == {
        trace_id: pytest.approx(0.2)
    }


def test_a_deleted_span_leaves_its_trace(store, reader, project):
    trace_id = str(uuid.uuid4())
    write(store, project, trace_id, "root", 1)
    write(store, project, trace_id, "child", 1, parent_span_id="root", **UPDATED)
    write(store, project, trace_id, "child", 2, parent_span_id="root", is_deleted=1)
    assert stored_rows(store, project) == 3

    assert reader.totals_by_trace_ids([trace_id], [project]) == {
        trace_id: (1000, 10, 5)
    }
    assert reader.cost_by_trace_ids([trace_id], [project]) == {
        trace_id: pytest.approx(0.1)
    }


def test_a_trace_with_only_a_deleted_span_has_no_totals(store, reader, project):
    trace_id = str(uuid.uuid4())
    write(store, project, trace_id, "root", 1)
    write(store, project, trace_id, "root", 2, is_deleted=1)
    assert stored_rows(store, project) == 2

    assert reader.totals_by_trace_ids([trace_id], [project]) == {}
    assert reader.cost_by_trace_ids([trace_id], [project]) == {}


def test_spans_and_traces_are_summed_apart(store, reader, project):
    first, second = str(uuid.uuid4()), str(uuid.uuid4())
    other_project = str(uuid.uuid4())
    write(store, project, first, "root", 1)
    write(store, project, first, "root", 2, **UPDATED)
    write(store, project, first, "child", 1, parent_span_id="root")
    # The same span ids in another trace, and in another project's copy of the
    # first trace, are other spans.
    write(store, project, second, "root", 1)
    write(store, project, second, "child", 1, parent_span_id="root", **UPDATED)
    write(store, project, second, "child", 2, parent_span_id="root")
    write(store, other_project, first, "root", 3, **UPDATED)
    assert stored_rows(store, project) == 6

    assert reader.totals_by_trace_ids([first, second], [project]) == {
        first: (2000, 30, 13),
        second: (1000, 20, 10),
    }
    costs = reader.cost_by_trace_ids([first, second], [project])
    assert costs == {first: pytest.approx(0.3), second: pytest.approx(0.2)}
    # Without a project, both projects' spans of the trace are counted.
    assert reader.totals_by_trace_ids([first])[first] == (2000, 50, 21)
    assert reader.cost_by_trace_ids([first])[first] == pytest.approx(0.5)


@pytest.mark.parametrize(
    "moved",
    [
        {"parent_span_id": "root"},
        {"observation_type": "tool"},
        {"service_name": "other-svc"},
        {"start_time": START + timedelta(hours=2)},
    ],
    ids=["parent", "type", "service", "start hour"],
)
def test_a_moved_span_counts_once(store, reader, project, moved):
    """A type, service or start-hour change stores the version under another
    sorting key, which no merge ever joins with the first."""
    trace_id = str(uuid.uuid4())
    write(store, project, trace_id, "root", 1)
    write(store, project, trace_id, "moved", 1)
    write(store, project, trace_id, "moved", 2, **{**UPDATED, **moved})
    assert stored_rows(store, project) == 3

    totals = reader.totals_by_trace_ids([trace_id], [project])
    assert totals[trace_id][1:] == (30, 13)
    assert reader.cost_by_trace_ids([trace_id], [project]) == {
        trace_id: pytest.approx(0.3)
    }


def test_a_span_moved_to_another_trace_counts_there_only(store, reader, project):
    old, new = str(uuid.uuid4()), str(uuid.uuid4())
    write(store, project, old, "root", 1)
    write(store, project, old, "moved", 1, parent_span_id="root", **UPDATED)
    write(store, project, old, "moved", 2, parent_span_id="root", is_deleted=1)
    write(store, project, new, "moved", 2, **UPDATED)
    assert stored_rows(store, project) == 4

    assert reader.totals_by_trace_ids([old, new], [project]) == {
        old: (1000, 10, 5),
        new: (2000, 20, 8),
    }
    assert reader.cost_by_trace_ids([old, new], [project]) == {
        old: pytest.approx(0.1),
        new: pytest.approx(0.2),
    }


def test_the_newest_version_decides_whether_a_cost_is_known(store, reader, project):
    priced, unpriced = str(uuid.uuid4()), str(uuid.uuid4())
    unknown = {"cost": 0.0, "attrs_string": {"fi.cost.kind": "unknown"}}
    write(store, project, priced, "root", 1, **unknown)
    write(store, project, priced, "root", 2, **UPDATED)
    write(store, project, unpriced, "root", 1)
    write(store, project, unpriced, "root", 2, **unknown)
    # A deleted span's unknown price does not hide the trace's known cost.
    write(store, project, priced, "gone", 1, **unknown)
    write(store, project, priced, "gone", 2, is_deleted=1, **unknown)
    assert stored_rows(store, project) == 6

    assert reader.cost_by_trace_ids([priced, unpriced], [project]) == {
        priced: pytest.approx(0.2),
        unpriced: None,
    }


def test_a_known_zero_cost_is_not_an_unknown_one(store, reader, project):
    free, mixed = str(uuid.uuid4()), str(uuid.uuid4())
    zero = {"cost": 0.0, "attrs_string": {"fi.cost.kind": "provider_reported"}}
    unknown = {"cost": 0.0, "attrs_string": {"fi.cost.kind": "unknown"}}
    write(store, project, free, "root", 1, **unknown)
    write(store, project, free, "root", 2, **zero)
    write(store, project, mixed, "root", 1, **UPDATED)
    write(store, project, mixed, "child", 1, parent_span_id="root")
    write(store, project, mixed, "child", 2, parent_span_id="root", **unknown)
    assert stored_rows(store, project) == 5

    assert reader.cost_by_trace_ids([free, mixed], [project]) == {
        free: 0.0,
        mixed: None,
    }


NO_TOKENS = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}


@pytest.mark.parametrize(
    "versions, expected",
    [
        ([("root", 1, {}), ("root", 2, {"cost": None})], None),
        ([("root", 2, {"cost": None}), ("root", 1, {})], None),
        ([("root", 1, {"cost": None}), ("root", 2, UPDATED)], 0.2),
        ([("root", 1, {"cost": None}), ("root", 2, {"cost": 0.0})], 0.0),
        ([("root", 1, {}), ("child", 1, {"cost": None})], None),
        (
            [
                ("root", 1, {}),
                ("child", 1, {"cost": None}),
                ("child", 2, {"cost": None, "is_deleted": 1}),
            ],
            0.1,
        ),
        (
            [
                ("root", 1, {}),
                (
                    "child",
                    1,
                    {"cost": None, "observation_type": "tool", **NO_TOKENS},
                ),
            ],
            0.1,
        ),
        (
            [
                ("root", 1, {}),
                (
                    "child",
                    1,
                    {
                        "cost": None,
                        "attrs_string": {"fi.usage.contribution": "none"},
                    },
                ),
            ],
            0.1,
        ),
    ],
    ids=[
        "price replaced by null",
        "newest null arrives first",
        "null replaced by price",
        "null replaced by zero",
        "null beside a price",
        "deleted null",
        "null without usage",
        "null on a summary",
    ],
)
def test_a_null_cost_is_unknown_not_zero(nullable_store, project, versions, expected):
    """A span whose newest cost is NULL leaves its trace's cost unknown, unless
    the span is deleted or has no usage of its own to charge for."""
    trace_id = str(uuid.uuid4())
    for span_id, version, fields in versions:
        write(nullable_store, project, trace_id, span_id, version, **fields)
    assert stored_rows(nullable_store, project) == len(versions)

    costs = reader_of(nullable_store).cost_by_trace_ids([trace_id], [project])
    assert costs == {trace_id: None if expected is None else pytest.approx(expected)}
