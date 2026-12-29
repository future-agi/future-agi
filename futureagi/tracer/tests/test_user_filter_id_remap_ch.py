"""Live ClickHouse check: the user filter follows the end-user ID remap.

The legacy ``tracer_enduser`` dimension stays keyed by a user's old ID while
spans written after the remap cutover carry the new ID, and a consolidated
duplicate's spans carry a sibling old ID. Filtering by that user must find all
of them, as the list and analytics readers do, and a negated filter must
exclude all of them.

Runs only against the test ClickHouse sidecar (see ``conftest``), inside a
uniquely named database that is dropped afterwards.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from conftest import (
    _ch_test_apply_v2_schema,
    _ch_test_native_client,
    _ch_test_owned_database,
)
from tracer.services.clickhouse.query_builders.filters import ClickHouseFilterBuilder
from tracer.services.clickhouse.query_builders.time_series import TimeSeriesQueryBuilder
from tracer.services.clickhouse.v2.query_builders.filters import (
    ClickHouseFilterBuilderV2,
)

pytestmark = pytest.mark.integration

ALICE_OLD = "10000000-0000-4000-8000-000000000001"
ALICE_DUPLICATE_OLD = "10000000-0000-4000-8000-000000000002"
ALICE_NEW = "20000000-0000-5000-8000-000000000001"
BOB = "30000000-0000-4000-8000-000000000003"
CAROL = "40000000-0000-4000-8000-000000000004"
ALICE_HASH = "hash-alice"

SPANS = [
    ("trace-alice-before", ALICE_OLD),
    ("trace-alice-after", ALICE_NEW),
    ("trace-alice-duplicate", ALICE_DUPLICATE_OLD),
    ("trace-bob", BOB),
    ("trace-carol", CAROL),
]
ALICE_TRACES = {"trace-alice-before", "trace-alice-after", "trace-alice-duplicate"}


@pytest.fixture(scope="module")
def ch_client():
    with (
        _ch_test_owned_database("_test_user_filter_remap_") as database,
        _ch_test_native_client(database=database) as client,
    ):
        client.execute(
            """
            CREATE TABLE tracer_enduser (
                id UUID,
                user_id String,
                user_id_type Nullable(String),
                user_id_hash Nullable(String),
                _peerdb_is_deleted UInt8,
                deleted UInt8,
                _peerdb_version Int64
            ) ENGINE = ReplacingMergeTree(_peerdb_version) ORDER BY id
            """
        )
        client.execute(
            """
            CREATE TABLE end_user_id_remap (
                old_id UUID,
                new_id UUID,
                version DateTime64(6, 'UTC') DEFAULT now64(6, 'UTC')
            ) ENGINE = ReplacingMergeTree(version) ORDER BY old_id
            """
        )
        client.execute(
            """
            CREATE TABLE spans (
                trace_id String,
                end_user_id Nullable(UUID),
                _peerdb_is_deleted UInt8,
                _peerdb_version Int64
            ) ENGINE = ReplacingMergeTree(_peerdb_version) ORDER BY trace_id
            """
        )
        client.execute(
            "INSERT INTO tracer_enduser "
            "(id, user_id, user_id_type, user_id_hash, _peerdb_is_deleted, deleted, "
            "_peerdb_version) VALUES",
            [
                (ALICE_OLD, "alice", None, ALICE_HASH, 0, 0, 1),
                (BOB, "bob", None, None, 0, 0, 1),
                (CAROL, "carol", None, None, 0, 0, 1),
            ],
            types_check=True,
        )
        # Alice's duplicate shares her new ID; Bob has a self-mapping row;
        # Carol was created after the cutover and has none.
        client.execute(
            "INSERT INTO end_user_id_remap (old_id, new_id) VALUES",
            [
                (ALICE_OLD, ALICE_NEW),
                (ALICE_DUPLICATE_OLD, ALICE_NEW),
                (BOB, BOB),
            ],
            types_check=True,
        )
        client.execute(
            "INSERT INTO spans (trace_id, end_user_id, _peerdb_is_deleted, "
            "_peerdb_version) VALUES",
            [(trace_id, end_user_id, 0, 1) for trace_id, end_user_id in SPANS],
            types_check=True,
        )
        yield client


def _matching_traces(
    ch_client, filter_op: str, filter_value, column_id: str = "user"
) -> set[str]:
    where, params = ClickHouseFilterBuilder(table="spans").translate(
        [
            {
                "column_id": column_id,
                "filter_config": {
                    "col_type": ClickHouseFilterBuilder.SYSTEM_METRIC,
                    "filter_type": "text",
                    "filter_op": filter_op,
                    "filter_value": filter_value,
                },
            }
        ]
    )
    rows = ch_client.execute(
        f"SELECT DISTINCT trace_id FROM spans WHERE {where}", params
    )
    return {row[0] for row in rows}


def test_user_filter_finds_traces_under_every_remapped_id(ch_client):
    assert _matching_traces(ch_client, "equals", "alice") == ALICE_TRACES


def test_negated_user_filter_excludes_every_remapped_id(ch_client):
    assert _matching_traces(ch_client, "not_equals", "alice") == {
        "trace-bob",
        "trace-carol",
    }


def test_user_filter_keeps_users_with_or_without_a_remap_row(ch_client):
    assert _matching_traces(ch_client, "equals", "bob") == {"trace-bob"}
    assert _matching_traces(ch_client, "equals", "carol") == {"trace-carol"}
    assert _matching_traces(ch_client, "in", ["bob", "carol"]) == {
        "trace-bob",
        "trace-carol",
    }


def test_user_id_hash_filter_finds_traces_under_every_remapped_id(ch_client):
    assert (
        _matching_traces(ch_client, "equals", ALICE_HASH, column_id="user_id_hash")
        == ALICE_TRACES
    )


def test_user_id_hash_null_ops_test_the_users_hash(ch_client):
    # Bob and Carol have an end user but no hash.
    assert (
        _matching_traces(ch_client, "is_not_null", None, column_id="user_id_hash")
        == ALICE_TRACES
    )
    assert _matching_traces(ch_client, "is_null", None, column_id="user_id_hash") == {
        "trace-bob",
        "trace-carol",
    }


# ─── v2: the Observe lists read ``end_users`` through ClickHouseFilterBuilderV2 ──

V2_PROJECT = uuid.uuid4()
V2_ORG = uuid.uuid4()
V2_T0 = datetime(2026, 8, 1, 12, tzinfo=UTC)
V2_USERS = {
    name: uuid.uuid4() for name in ("HASHED_OLD", "HASHED_NEW", "OTHER", "NO_HASH")
}
V2_HASH = "hash-v2"
V2_SPAN_USERS = {
    "span-hashed-old": V2_USERS["HASHED_OLD"],
    "span-hashed-new": V2_USERS["HASHED_NEW"],
    "span-other": V2_USERS["OTHER"],
    "span-no-hash": V2_USERS["NO_HASH"],
    "span-no-user": None,
}
V2_HASHED_SPANS = {"span-hashed-old", "span-hashed-new"}


def _v2_span(
    index: int,
    span_id: str,
    end_user_id,
    *,
    project_id: uuid.UUID = V2_PROJECT,
    trace_id: str | None = None,
    parent_span_id: str = "",
    total_tokens: int = 0,
):
    start = V2_T0 + timedelta(minutes=index)
    return {
        "project_id": project_id,
        "observation_type": "llm",
        "start_time": start,
        "trace_id": trace_id or str(uuid.uuid4()),
        "id": span_id,
        "parent_span_id": parent_span_id,
        "total_tokens": total_tokens,
        "name": "run",
        "end_time": start + timedelta(milliseconds=5),
        "latency_ms": 5,
        "end_user_id": end_user_id,
        "status": "OK",
        "cost": 0.001,
        "created_at": start,
        "is_deleted": 0,
        "_version": 1,
    }


@pytest.fixture(scope="module")
def v2_client():
    pytest.importorskip("clickhouse_connect")
    with _ch_test_owned_database("test_user_hash_filter_v2_") as database:
        _ch_test_apply_v2_schema(database)
        with _ch_test_native_client(database=database) as client:
            client.execute(
                "INSERT INTO end_users (project_id, end_user_id, organization_id, "
                "user_id, user_id_type, user_id_hash, first_seen, version, "
                "is_deleted) VALUES",
                [
                    (V2_PROJECT, V2_USERS[name], V2_ORG, name.lower(), None, user_hash)
                    + (V2_T0, V2_T0 + timedelta(seconds=1), 0)
                    for name, user_hash in (
                        ("HASHED_OLD", V2_HASH),
                        ("OTHER", "hash-other"),
                        ("NO_HASH", ""),
                    )
                ],
            )
            # The dimension stays keyed by the old ID; later spans carry the new.
            client.execute(
                "INSERT INTO end_user_id_remap (old_id, new_id) VALUES",
                [(V2_USERS["HASHED_OLD"], V2_USERS["HASHED_NEW"])],
            )
            rows = [
                _v2_span(index, span_id, end_user_id)
                for index, (span_id, end_user_id) in enumerate(V2_SPAN_USERS.items())
            ]
            client.execute(f"INSERT INTO spans ({', '.join(rows[0])}) VALUES", rows)
            yield client


def _v2_matching_spans(v2_client, filter_op: str, filter_value=None) -> set[str]:
    config = {
        "col_type": ClickHouseFilterBuilderV2.SYSTEM_METRIC,
        "filter_type": "text",
        "filter_op": filter_op,
    }
    if filter_value is not None:
        config["filter_value"] = filter_value
    where, params = ClickHouseFilterBuilderV2(
        table="spans", project_id=str(V2_PROJECT)
    ).translate([{"column_id": "user_id_hash", "filter_config": config}])
    rows = v2_client.execute(
        f"SELECT DISTINCT id FROM spans WHERE project_id = %(project_id)s "
        f"AND is_deleted = 0 AND {where}",
        {**params, "project_id": str(V2_PROJECT)},
    )
    return {row[0] for row in rows}


def test_v2_user_id_hash_equals_returns_the_users_spans(v2_client):
    assert _v2_matching_spans(v2_client, "equals", V2_HASH) == V2_HASHED_SPANS


def test_v2_user_id_hash_null_ops_test_the_users_hash(v2_client):
    assert _v2_matching_spans(v2_client, "is_not_null") == {
        *V2_HASHED_SPANS,
        "span-other",
    }
    assert _v2_matching_spans(v2_client, "is_null") == {
        "span-no-hash",
        "span-no-user",
    }


# ─── The trace list and the trace graph select the same traces ──────────────

PARITY_PROJECT = uuid.uuid4()
PARITY_USERS = {
    name: uuid.uuid4() for name in ("HASHED_OLD", "HASHED_NEW", "OTHER", "NO_HASH")
}
PARITY_HASH = "hash-parity"
# trace -> spans as (end user, total tokens); the first span is the root.
# Token counts are powers of two, so a graph's token sum names its traces.
PARITY_TRACES = {
    "mixed": [(PARITY_USERS["HASHED_NEW"], 1), (None, 2)],
    "other": [(PARITY_USERS["OTHER"], 4)],
    "no-hash": [(PARITY_USERS["NO_HASH"], 8)],
    "no-user": [(None, 16)],
}


@pytest.fixture(scope="module")
def parity_trace_ids(v2_client) -> dict[str, str]:
    v2_client.execute(
        "INSERT INTO end_users (project_id, end_user_id, organization_id, "
        "user_id, user_id_type, user_id_hash, first_seen, version, "
        "is_deleted) VALUES",
        [
            (PARITY_PROJECT, PARITY_USERS[name], V2_ORG, name.lower(), None)
            + (user_hash, V2_T0, V2_T0 + timedelta(seconds=1), 0)
            for name, user_hash in (
                ("HASHED_OLD", PARITY_HASH),
                ("OTHER", "hash-other"),
                ("NO_HASH", ""),
            )
        ],
    )
    # The dimension stays keyed by the old ID; the root carries the new one.
    v2_client.execute(
        "INSERT INTO end_user_id_remap (old_id, new_id) VALUES",
        [(PARITY_USERS["HASHED_OLD"], PARITY_USERS["HASHED_NEW"])],
    )
    trace_ids = {name: str(uuid.uuid4()) for name in PARITY_TRACES}
    rows = []
    for name, spans in PARITY_TRACES.items():
        root_id = f"parity-{name}-0"
        for position, (end_user_id, tokens) in enumerate(spans):
            rows.append(
                _v2_span(
                    len(rows),
                    f"parity-{name}-{position}",
                    end_user_id,
                    project_id=PARITY_PROJECT,
                    trace_id=trace_ids[name],
                    parent_span_id="" if position == 0 else root_id,
                    total_tokens=tokens,
                )
            )
    v2_client.execute(f"INSERT INTO spans ({', '.join(rows[0])}) VALUES", rows)
    return trace_ids


def _hash_filter(filter_op: str, filter_value=None) -> dict:
    config = {
        "col_type": ClickHouseFilterBuilderV2.SYSTEM_METRIC,
        "filter_type": "text",
        "filter_op": filter_op,
    }
    if filter_value is not None:
        config["filter_value"] = filter_value
    return {"column_id": "user_id_hash", "filter_config": config}


@pytest.mark.parametrize(
    "filter_op,filter_value,expected",
    [
        ("equals", PARITY_HASH, {"mixed"}),
        ("is_not_null", None, {"mixed", "other"}),
        ("is_null", None, {"no-hash", "no-user"}),
    ],
)
def test_user_id_hash_trace_list_and_graph_select_the_same_traces(
    v2_client, parity_trace_ids, filter_op, filter_value, expected
):
    hash_filter = _hash_filter(filter_op, filter_value)
    where, params = ClickHouseFilterBuilderV2(
        table="spans",
        project_id=str(PARITY_PROJECT),
        query_mode=ClickHouseFilterBuilderV2.QUERY_MODE_TRACE,
    ).translate([hash_filter])
    listed = {
        row[0]
        for row in v2_client.execute(
            f"SELECT DISTINCT trace_id FROM spans WHERE project_id = %(project_id)s "
            f"AND is_deleted = 0 AND {where}",
            {**params, "project_id": str(PARITY_PROJECT)},
        )
    }

    sql, graph_params = TimeSeriesQueryBuilder(
        project_id=str(PARITY_PROJECT),
        filters=[hash_filter],
        interval="hour",
        observe_type="trace",
        exact_snapshot=True,
        start_date=V2_T0 - timedelta(hours=1),
        end_date=V2_T0 + timedelta(hours=1),
    ).build()
    rows, columns = v2_client.execute(sql, graph_params, with_column_types=True)
    names = [name for name, _ in columns]
    buckets = [dict(zip(names, row, strict=True)) for row in rows]

    assert listed == {parity_trace_ids[name] for name in expected}
    assert sum(int(b["traffic_count"]) for b in buckets) == len(expected)
    # Every span of a selected trace contributes, the user-less child too.
    assert sum(int(b["total_tokens"]) for b in buckets) == sum(
        tokens for name in expected for _, tokens in PARITY_TRACES[name]
    )
